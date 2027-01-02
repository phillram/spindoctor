"""Launch-test games through RocketLauncher, the way HyperSpin starts them.

``spindoctor test`` picks games from the HyperSpin wheels, checks each one's
files with the RocketLauncher rules ``doctor`` uses (:mod:`spindoctor.rl_rom_paths`),
then runs ``RocketLauncher.exe "<system>" "<game>"``, watches what opens and
judges it: didn't start, closed by itself, RocketLauncher closed with the game
still running, an error pop-up, a Windows crash report, not responding,
errors in RocketLauncher's log, a black screen.  It takes a screenshot,
closes the game with the system's exit key and moves on.

RocketLauncher records every launch in its play statistics, which the
Recently Played and Most Played wheels are built from.  A run backs those
files up first and puts them back after every game.  A recovery takes out only
the launch that was cut off: games may have been played since.

A run can be killed at any moment: the GUI's Stop ends the worker with
``TerminateProcess``, so no ``finally`` runs.  Anything that changes
something outside the run folder is written to the run's journal first, and
:func:`recover` finishes a run that didn't end: it closes what the run left
open and puts the statistics back.

The Windows calls live in :mod:`spindoctor._win32`.  This module only sees
them through a *platform* object (:class:`WindowsPlatform`), so tests drive it
with fakes.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import random
import re
import shutil
import struct
import time
import zlib
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import Callable, Iterable, Optional

from . import _testrun
from ._undo import checkpoint
from ._utils import atomic_write_bytes, unique_path, win_safe_stem
from ._win32 import Control, ProcInfo, Shot, WinInfo
from .config import Config
from .rl_rom_paths import _RomLookup, _raw_game_names
from .rocketlauncher import _read_rl_ini


# ─── settings ─────────────────────────────────────────────────────────────────

# Programs RocketLauncher starts that are not the game: AutoHotkey modules,
# archive and disc-image tools, keymappers, lightgun helpers, launchers.
BUILTIN_HELPERS = frozenset({
    "autohotkey.exe", "autohotkeya32.exe", "autohotkeyu32.exe", "autohotkeyu64.exe",
    "7z.exe", "7za.exe", "conhost.exe", "cmd.exe", "wscript.exe", "cscript.exe",
    "dtlite.exe", "dtagent.exe", "dthelper.exe",
    "xpadder.exe", "joytokey.exe", "antimicro.exe",
    "dxwnd.exe", "demulshooter.exe", "demulshooterx64.exe", "blockinput.exe",
    "ledblinky.exe", "werfault.exe", "cabvol.exe",
    "steam.exe", "steamwebhelper.exe", "epicgameslauncher.exe", "galaxyclient.exe",
})

# Windows programs that are never the game.
SYSTEM_PROCESSES = frozenset({
    "explorer.exe", "applicationframehost.exe", "shellexperiencehost.exe",
    "startmenuexperiencehost.exe", "searchui.exe", "searchapp.exe", "textinputhost.exe",
    "lockapp.exe", "systemsettings.exe", "powershell.exe", "pwsh.exe",
    "windowsterminal.exe", "openconsole.exe", "hyperspin.exe", "rocketlauncher.exe",
    "taskmgr.exe", "dwm.exe", "ctfmon.exe", "smartscreen.exe",
})

# Game stores. RocketLauncher hands one a link (steam://...), and the copy that
# was already running starts the game, as a child of its own.
STORE_CLIENTS = frozenset({
    "steam.exe", "epicgameslauncher.exe", "galaxyclient.exe", "origin.exe", "eadesktop.exe",
    "upc.exe", "ubisoftconnect.exe", "battle.net.exe",
})

# Words in a pop-up's title that mean something went wrong.
DEFAULT_ERROR_WORDS = (r"error|fail|missing|not found|exception|crash|cannot|can't|unable|"
                       r"bios|stopped working|corrupt|invalid|not responding")

PASS, WARN, FAIL, SKIPPED = "PASS", "WARN", "FAIL", "SKIPPED"

# Seconds a launch gets, once RocketLauncher has closed by itself, before the
# last look for what it left running: a launcher may still be starting the game.
LEFT_RUNNING_GRACE = 2

# Characters of a pop-up's own text (read from its controls) a reason quotes.
POPUP_TEXT_LIMIT = 300
# Button captions that add nothing to what a pop-up says (a message box's own).
_STOCK_BUTTONS = frozenset({"ok", "cancel", "yes", "no", "abort", "retry", "ignore", "try again",
                            "continue", "help", "close"})
_SS_PICTURES = frozenset({0x3, 0xE, 0xF})               # a Static's icon, bitmap or metafile: no words
_BS_PUSH = frozenset({0x0, 0x1, 0xB, 0xC, 0xD, 0xE, 0xF})  # push, owner-drawn, split and command-link buttons
# Control classes with words in them: Windows' own, and .NET forms' (WindowsForms10.STATIC.app.0.2bf8098_r6_ad1).
_CONTROL_RE = re.compile(r"(?:WindowsForms\d+\.)?(Static|Edit|Button|RichEdit\w*)(?:\.|$)", re.I)

_LOG_ERROR_RE = re.compile(r"^\d\d:\d\d:\d\d:\d{3} \| (?:RL|MD) \|\s+ERROR\s+\|[^|]*\|\s*(.+?)\s*$", re.M)
_LOG_PID_RE = re.compile(r"Process ID: (\d+)")
_LOG_WAIT_PID_RE = re.compile(r"\bPID:? \"?(\d+)")
_WER_TARGET_RE = re.compile(r"-p\s+(\d+)")


@dataclass
class RunSettings:
    game_seconds: int = 20
    launch_timeout: int = 90
    close_timeout: int = 25
    cooldown: int = 3
    per_system: int = 3
    screenshot_width: int = 480
    helpers: frozenset = BUILTIN_HELPERS
    ignore_log_errors: tuple = ("No CRC defined",)
    error_words: str = DEFAULT_ERROR_WORDS
    hyperspin_timeout: int = 180
    ignore_hyperspin_log: tuple = ()
    skip_intro: bool = True
    popup_grace: int = 5            # seconds a game's dialog box may stay (LaunchWatch)
    black_rechecks: int = 3         # more looks at a screen that looked black (0 = judge the first)
    black_recheck_gap: int = 2      # seconds between those looks


def settings_from_config(config: Config, seconds: Optional[int] = None) -> RunSettings:
    """The ``test_*`` config keys as :class:`RunSettings`.

    ``test_helper_processes`` entries are added to the built-in helper list;
    an entry starting with ``!`` takes a built-in one out."""
    helpers = set(BUILTIN_HELPERS)
    for name in config.test_helper_processes:
        name = name.strip().lower()
        if name.startswith("!"):
            helpers.discard(name[1:].strip())
        elif name:
            helpers.add(name)
    return RunSettings(
        game_seconds=seconds if seconds else config.test_game_seconds,
        launch_timeout=config.test_launch_timeout,
        close_timeout=config.test_close_timeout,
        cooldown=config.test_cooldown,
        per_system=config.test_per_system,
        screenshot_width=config.test_screenshot_width,
        helpers=frozenset(helpers),
        ignore_log_errors=tuple(s for s in config.test_ignore_log_errors if s.strip()),
        error_words=config.test_error_window_words or DEFAULT_ERROR_WORDS,
        hyperspin_timeout=config.test_hyperspin_timeout,
        ignore_hyperspin_log=tuple(s for s in config.test_ignore_hyperspin_log if s.strip()),
        skip_intro=config.test_skip_intro_video,
        popup_grace=config.test_popup_grace,
        black_rechecks=config.test_black_rechecks,
        black_recheck_gap=config.test_black_recheck_gap,
    )


# ─── picking games ────────────────────────────────────────────────────────────

@dataclass
class PlannedGame:
    system: str
    game: str
    description: str = ""
    genre: str = ""
    emulator: str = ""
    reason: str = ""  # why it is not launched ("" = launch it)
    fix: str = ""
    doctor: str = ""  # `doctor` findings for this game, "; "-separated (gametest_notes)

    @property
    def launch(self) -> bool:
        return not self.reason


@dataclass
class Plan:
    games: list[PlannedGame] = field(default_factory=list)
    skipped_systems: list[tuple[str, str]] = field(default_factory=list)  # (system, why)
    unmatched: list[tuple[str, str]] = field(default_factory=list)  # (--game name that gave no game, why)

    @property
    def to_launch(self) -> list[PlannedGame]:
        return [g for g in self.games if g.launch]


class PlanError(ValueError):
    """The selection can't be turned into a plan (unknown wheel, nothing set up)."""


def main_menu_wheels(config: Config) -> list[str]:
    """The wheels on HyperSpin's Main Menu, in menu order."""
    from .health import _main_menu_wheels

    return _main_menu_wheels(config.databases_dir / "Main Menu" / "Main Menu.xml")


def _hyperspin_launches_itself(config: Config, system: str) -> bool:
    """``[exe info] hyperlaunch=false`` in HyperSpin's ``Settings\\<System>.ini``:
    HyperSpin starts these games itself, not through RocketLauncher."""
    ini = _read_rl_ini(Path(config.hyperspin_dir) / "Settings" / f"{system}.ini")
    return ini.get("exe info", {}).get("hyperlaunch", "").strip().lower() == "false"


def _wheel_entries(config: Config, system: str):
    from .database import load_database

    try:
        return list(load_database(system, config.databases_dir).iter_xml_order())
    except Exception:  # noqa: BLE001 - a broken database is check_databases' job
        return []


def check_game(
    look: _RomLookup, system: str, name: str, raw: Optional[dict] = None,
    overrides: Optional[dict] = None,
) -> tuple[str, str, str]:
    """``(emulator, problem, fix)`` for one game, by RocketLauncher's own rules.

    *problem* is "" when RocketLauncher has what it needs: settings for the
    system, an emulator with an ``Emu_Path`` that exists and a module, and,
    unless ``Skipchecks`` says not to look, the game's file in ``Rom_Path``.
    *raw* is :func:`_raw_game_names` for the wheel, *overrides* its ``Games.ini``."""
    src, other = look.game_source(system, name, overrides)
    games_ini = look.settings_dir / system / "Games.ini"
    if src is None:
        if other:
            return "", (f"Games.ini sends it to system {other}, which has no RocketLauncher "
                        f"settings"), f"Fix System= for [{name}] in {games_ini}"
        return "", f"RocketLauncher has no settings for {system}", (
            f"Set up {system} in RocketLauncherUI (Settings\\{system}\\Emulators.ini)")
    if src.stops:
        return src.emulator, f"RocketLauncher stops before looking for it: {src.stops}", src.stop_fix
    problems = look.emulator_problems(src, name)
    settings_system = other or system
    if (not look.skips_rom_check(settings_system) and src.exts and src.checkable()
            and not look.found(src, [name, raw[name]] if raw and name in raw else [name])):
        tried = ", ".join(f".{e}" if e else "(no extension)" for e in src.exts)
        problems.append((f"game file not found in Rom_Path ({tried})",
                         f"Check Rom_Path in {src.ini} and Rom_Extension in {src.ext_where}"))
    if not problems:
        return src.emulator, "", ""
    return (src.emulator, "; ".join(p for p, _f in problems),
            "; ".join(f for _p, f in problems))


def _resolve_wheels(config: Config, systems: list[str], all_systems: bool) -> list[str]:
    menu = main_menu_wheels(config)
    if all_systems:
        if not menu:
            raise PlanError("No wheels found in HyperSpin's Main Menu.xml. Check hyperspin_dir.")
        return menu
    by_low = {w.lower(): w for w in menu}
    out: list[str] = []
    for name in systems:
        hit = by_low.get(name.strip().lower())
        if hit is None:
            if (config.databases_dir / name / f"{name}.xml").is_file():
                hit = name  # not on the Main Menu, but it has a wheel database
            else:
                raise PlanError(f"No wheel named {name!r} on the Main Menu.")
        if hit not in out:
            out.append(hit)
    return out


def pick_games(
    config: Config,
    *,
    systems: Optional[list[str]] = None,
    all_systems: bool = False,
    genres: Optional[list[str]] = None,
    games: Optional[list[str]] = None,
    all_games: bool = False,
    count: Optional[int] = None,
    per_system: Optional[int] = None,
    seed: Optional[int] = None,
    include_skipped: bool = False,
) -> Plan:
    """Turn a selection into a :class:`Plan`, each game checked by :func:`check_game`.

    With ``--game`` patterns or ``--all`` every matching game is listed, and
    the ones that can't launch say why.  Random picks (``count`` in total,
    ``per_system`` per wheel) only draw from games that can launch, as the
    PowerShell tester's Quick mode did.  A game named in full is no random
    pick: it is listed on top of them, and a name that gives no game goes into
    ``Plan.unmatched`` with the reason.  Without ``--system`` a genre or game
    pattern searches every wheel.  Entries that aren't games
    (:mod:`spindoctor.not_games`: Shut Down Cabinet and the like) are never
    launched, even on a wheel that is named."""
    from ._wheels import synthetic_names
    from .edit import genre_matches
    from .genmedia import name_matches
    from .not_games import NotGames, not_a_game

    systems = list(systems or [])
    genres = [g for g in (genres or []) if g.strip()]
    patterns = [p.strip() for p in (games or []) if p.strip()]
    typed = {p.lower() for p in patterns}
    if not systems and not all_systems:
        if not (genres or patterns):
            raise PlanError("Name the wheels to test with --system, or use --all-systems.")
        all_systems = True
    wheels = _resolve_wheels(config, systems, all_systems)
    named = {s.lower() for s in systems}
    if not all_games and count is None and per_system is None and not patterns:
        per_system = config.test_per_system
    rng = random.Random(seed)
    look = _RomLookup(Path(config.rocketlauncher_dir))
    nag = NotGames(look)
    synthetic = {s.lower() for s in synthetic_names(config)} if config.test_skip_custom_wheels else set()
    skip_list = {s.strip().lower() for s in config.test_skip_systems}

    plan = Plan()
    everything: list[PlannedGame] = []
    chance: list[PlannedGame] = []
    found: set[str] = set()         # patterns that gave a game
    left_out: dict[str, str] = {}   # ... and why others that fit one didn't
    read: list[str] = []
    for system in wheels:
        low = system.lower()
        chosen = include_skipped or low in named
        own = look.source(system)
        why = ""
        if _hyperspin_launches_itself(config, system):
            why = "HyperSpin starts these games itself, not through RocketLauncher"
        elif own is None:
            why = "RocketLauncher has no settings for this wheel"
        elif low in synthetic and not chosen:
            why = "SpinDoctor's own Custom Wheel; its games come from other wheels"
        elif low in skip_list and not chosen:
            why = "on the test_skip_systems list"
        elif (config.test_skip_pclauncher and own.emulator.lower() == "pclauncher"
              and not chosen):
            why = "its games use PCLauncher (test_skip_pclauncher)"
        if why:
            plan.skipped_systems.append((system, why))
            continue
        in_wheel = _wheel_entries(config, system)
        entries = [e for e in in_wheel if e.enabled != "No"]
        if genres:
            entries = [e for e in entries if any(genre_matches(e.genre, g) for g in genres)]
        if patterns:
            kept = {id(e) for e in entries}
            wanted: set[int] = set()
            for p in patterns:
                fits = [e for e in in_wheel if name_matches(p, e.name)]
                wanted.update(id(e) for e in fits)
                if any(id(e) in kept for e in fits):
                    found.add(p)
                elif fits:
                    left_out[p] = (f"it is turned off in the game list of {system}"
                                   if all(e.enabled == "No" for e in fits) else "its genre isn't the one picked")
            entries = [e for e in entries if id(e) in wanted]
        read.append(system)
        if not entries:
            continue
        raw = _raw_game_names(system, config.databases_dir)
        overrides = look.game_overrides(system)
        checked: list[PlannedGame] = []
        for e in entries:
            emu, problem, fix = check_game(look, system, e.name, raw, overrides)
            item = PlannedGame(system, e.name, e.description or "", e.genre or "", emu, problem, fix)
            why = nag.why(system, e.name, e.description or "")
            if why:
                item.reason, item.fix = not_a_game(why), ""
            elif (not problem and config.test_skip_pclauncher and not chosen
                  and emu.lower() == "pclauncher"):
                item.reason = "uses PCLauncher (test_skip_pclauncher)"
            checked.append(item)
        if all_games or (patterns and count is None and per_system is None):
            plan.games.extend(checked)
            continue
        ok = [g for g in checked if g.launch and g.game.lower() not in typed]
        if per_system is not None:
            chosen_ids = {id(g) for g in rng.sample(ok, min(per_system, len(ok)))}
            plan.games.extend(g for g in checked if id(g) in chosen_ids or g.game.lower() in typed)
        else:
            everything.extend(checked)
            chance.extend(ok)
    if count is not None:
        chosen_ids = {id(g) for g in rng.sample(chance, min(count, len(chance)))}
        plan.games.extend(g for g in everything if id(g) in chosen_ids or g.game.lower() in typed)
    if read:
        where = read[0] if len(read) == 1 else "the wheels picked"
        plan.unmatched = [(p, left_out.get(p) or f"no game on {where} has that name")
                          for p in patterns if p not in found]
    from .gametest_notes import add_notes

    add_notes(config, plan.games, look)
    return plan


# ─── exit keys and the RocketLauncher log ─────────────────────────────────────

_VK_NAMES = {
    "esc": 0x1B, "escape": 0x1B, "enter": 0x0D, "return": 0x0D, "tab": 0x09, "space": 0x20,
    "backspace": 0x08, "bs": 0x08, "delete": 0x2E, "del": 0x2E, "insert": 0x2D, "ins": 0x2D,
    "home": 0x24, "end": 0x23, "pgup": 0x21, "pgdn": 0x22, "pause": 0x13,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "shift": 0x10, "lshift": 0xA0, "rshift": 0xA1, "ctrl": 0x11, "control": 0x11,
    "lctrl": 0xA2, "rctrl": 0xA3, "lcontrol": 0xA2, "rcontrol": 0xA3,
    "alt": 0x12, "lalt": 0xA4, "ralt": 0xA5,
}


def virtual_key(name: str) -> int:
    """An AutoHotkey key name (``Esc``, ``F12``, ``~1``, ``Numpad5``) as a
    virtual-key code, or -1 for one that isn't a keyboard key."""
    key = name.strip().lstrip("~$*!^+#").strip().lower()
    if not key:
        return -1
    if key in _VK_NAMES:
        return _VK_NAMES[key]
    m = re.fullmatch(r"f([1-9]|1[0-9]|2[0-4])", key)
    if m:
        return 0x6F + int(m.group(1))
    m = re.fullmatch(r"numpad([0-9])", key)
    if m:
        return 0x60 + int(m.group(1))
    if re.fullmatch(r"[a-z0-9]", key):
        return ord(key.upper())
    return -1


@dataclass
class ExitKey:
    vks: list[int]
    hold_ms: int
    text: str


def exit_key(look: _RomLookup, system: str) -> ExitKey:
    """The key RocketLauncher closes *system*'s games with: ``[Exit]
    Exit_Emulator_Key`` (``Esc``, ``H500:Esc`` to hold it 500 ms, ``~1 & ~2``
    for a combination, ``|`` between alternatives).  Joystick alternatives
    are passed over; with nothing usable, Esc."""
    raw = look.rl_setting(system, "exit", "exit_emulator_key", "").strip() or "Esc"
    wait = look.rl_setting(system, "exit", "exit_emulator_key_wait", "0").strip()
    hold = int(wait) if wait.isdigit() else 0
    for alt in raw.split("|"):
        alt = alt.strip()
        m = re.match(r"^H(\d+):(.*)$", alt, re.I)
        h = 0
        if m:
            h, alt = int(m.group(1)), m.group(2)
        if "joy" in alt.lower():
            continue
        vks = [virtual_key(part) for part in alt.split("&")]
        if vks and all(v >= 0 for v in vks):
            return ExitKey(vks, max(hold, h) + 150, raw)
    return ExitKey([0x1B], hold + 150, raw)


def read_log(path: Path, since: Optional[float] = None) -> str:
    """RocketLauncher's log, or "" when it is missing or older than *since*
    (RocketLauncher starts a new log for every launch)."""
    from ._text import read_windows_text

    try:
        if since is not None and path.stat().st_mtime < since - 2:
            return ""
        return read_windows_text(path)
    except OSError:
        return ""


def log_errors(text: str, ignore: tuple = ()) -> list[str]:
    """The ``ERROR`` lines of a RocketLauncher log, minus *ignore* substrings."""
    out: list[str] = []
    for m in _LOG_ERROR_RE.finditer(text or ""):
        msg = m.group(1)
        if any(i.lower() in msg.lower() for i in ignore):
            continue
        if msg not in out:
            out.append(msg)
    return out


def log_pids(text: str) -> list[int]:
    """The ``Process ID: N`` lines: programs RocketLauncher says it started."""
    return [int(m.group(1)) for m in _LOG_PID_RE.finditer(text or "")]


def waited_pids(text: str) -> list[int]:
    """The PIDs RocketLauncher's module says it waits for (PCLauncher's
    ``Waiting for PID: N`` and ``... PID "N" to close``)."""
    return [int(m.group(1)) for m in _LOG_WAIT_PID_RE.finditer(text or "")]


# ─── screenshots ──────────────────────────────────────────────────────────────

def looks_black(pixels: bytes, width: int, height: int,
                region: Optional[tuple[int, int, int, int]] = None) -> bool:
    """Whether the middle of *region* (``left, top, width, height``; the
    whole screen when None or tiny) is black: no sampled pixel brighter than
    24 of 255.  The middle only, because bezels around a game are often bright."""
    rx, ry, rw, rh = 0, 0, width, height
    if region:
        rx, ry = max(0, region[0]), max(0, region[1])
        rw, rh = min(region[2], width - rx), min(region[3], height - ry)
        if rw < 40 or rh < 40:
            rx, ry, rw, rh = 0, 0, width, height
    x0, x1 = rx + int(rw * 0.3), rx + int(rw * 0.7)
    y0, y1 = ry + int(rh * 0.2), ry + int(rh * 0.8)
    step_x, step_y = max(1, (x1 - x0) // 24), max(1, (y1 - y0) // 16)
    brightest = 0.0
    for y in range(y0, y1, step_y):
        row = y * width * 4
        for x in range(x0, x1, step_x):
            i = row + x * 4
            lum = 0.114 * pixels[i] + 0.587 * pixels[i + 1] + 0.299 * pixels[i + 2]  # B, G, R
            if lum > brightest:
                brightest = lum
    return brightest < 24


def encode_png(width: int, height: int, bgra: bytes) -> bytes:
    """32-bit BGRA rows as an RGB PNG, with nothing but the standard library."""
    rgb = bytearray(width * height * 3)
    rgb[0::3] = bgra[2::4]
    rgb[1::3] = bgra[1::4]
    rgb[2::3] = bgra[0::4]
    stride = width * 3
    raw = b"".join(b"\x00" + bytes(rgb[y * stride:(y + 1) * stride]) for y in range(height))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6))
            + chunk(b"IEND", b""))


def encode_image(width: int, height: int, bgra: bytes) -> tuple[bytes, str]:
    """``(file bytes, extension)``: JPEG through Pillow when it is installed, else PNG."""
    try:
        from PIL import Image
    except ImportError:
        return encode_png(width, height, bgra), "png"
    img = Image.frombuffer("RGB", (width, height), bgra, "raw", "BGRX", 0, 1)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=75)
    return buf.getvalue(), "jpg"


# ─── the platform ─────────────────────────────────────────────────────────────

class WindowsPlatform:
    """The real thing: :mod:`spindoctor._win32`, ``subprocess`` and the clock."""

    def __init__(self) -> None:
        from . import _win32

        self._w = _win32
        _win32.make_dpi_aware()

    def list_processes(self) -> list[ProcInfo]:
        return self._w.list_processes()

    def list_windows(self) -> list[WinInfo]:
        return self._w.list_windows()

    def control_texts(self, hwnd: int) -> list[Control]:
        return self._w.control_texts(hwnd)

    def foreground_pid(self) -> int:
        return self._w.foreground_pid()

    def bring_to_front(self, hwnd: int) -> None:
        self._w.bring_to_front(hwnd)

    def is_hung(self, hwnd: int) -> bool:
        return self._w.is_hung(hwnd)

    def press_keys(self, vks: list[int], hold_ms: int) -> None:
        self._w.press_keys(vks, hold_ms)

    def click(self, x: int, y: int, hold_ms: int, right: bool = False) -> None:
        self._w.click(x, y, hold_ms, right)

    def client_rect(self, hwnd: int) -> Optional[tuple[int, int, int, int]]:
        return self._w.client_rect(hwnd)

    def type_keys(self, vks: list[int]) -> None:
        self._w.type_keys(vks)

    def close_window(self, hwnd: int) -> None:
        self._w.close_window(hwnd)

    def terminate(self, pid: int) -> bool:
        return self._w.terminate(pid)

    def start_time(self, pid: int) -> Optional[float]:
        return self._w.process_start_time(pid)

    def image_path(self, pid: int) -> str:
        return self._w.process_image_path(pid)

    def watch_folder(self, root: str):
        return self._w.DirectoryWatcher(root)

    def command_line(self, pid: int) -> str:
        return self._w.command_line(pid)

    def screen_size(self) -> tuple[int, int]:
        _l, _t, w, h = self._w.screen_rect()
        return w, h

    def capture(self, thumb_width: int) -> Optional[Shot]:
        return self._w.capture_screen(thumb_width)

    def start(self, args: list[str], cwd: str):
        return self._w.start_process(args, cwd)

    def idle_seconds(self) -> float:
        return self._w.idle_seconds()

    def monitor_count(self) -> int:
        return self._w.monitor_count()

    def keep_display_on(self, on: bool) -> None:
        self._w.keep_display_on(on)

    def watch_inputs(self):
        return self._w.InputWatcher()

    def worker_pid(self) -> int:
        return os.getpid()

    def now(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


def _wait_exit(platform, proc, timeout: float) -> bool:
    """Wait up to *timeout* seconds for *proc* to end."""
    end = platform.now() + timeout
    while proc.poll() is None:
        if platform.now() >= end:
            return False
        platform.sleep(0.5)
    return True


# ─── judging one launch ───────────────────────────────────────────────────────

@dataclass
class Observation:
    game_windows: list[WinInfo]
    error_windows: list[WinInfo]
    alive_game: dict[int, str]
    crash: bool
    busy: bool
    alive: dict[int, str]
    popups: list[WinInfo] = field(default_factory=list)  # dialog boxes on screen, still in their grace


class LaunchWatch:
    """What RocketLauncher has started, poll by poll.

    *owned* collects the processes RocketLauncher started (its new
    descendants, plus the PIDs its log names), minus helpers, and the new
    programs with a big window that lead back to it some other way
    (:meth:`_leads_here`: a game Steam started).  *seen* collects the other
    new programs with a big window.  They are judged like the game, as one
    may be it, but never ended: one may just as well be something the user
    or Windows opened.  Pop-ups
    are small windows of a dialog class (``#32770``) or with an error word in
    the title, from those programs, RocketLauncher or WerFault.  *reached*
    collects every new descendant seen, helpers included, for
    :meth:`left_running`.  Given *says* (a pop-up -> what it says, as
    :func:`popup_says` puts it), each pop-up is read while it is on screen,
    for :meth:`named`."""

    def __init__(self, rl_pid: int, before: dict[int, str], settings: RunSettings,
                 screen: tuple[int, int], game_names: list[str],
                 wer_target: Callable[[int], Optional[int]],
                 says: Optional[Callable[[WinInfo], str]] = None):
        self.rl_pid = rl_pid
        self.before = before
        self.helpers = settings.helpers
        self.screen = screen
        self.game_names = [n for n in game_names if len(n) >= 3]
        self.error_re = re.compile(settings.error_words, re.I)
        self.grace = settings.popup_grace
        self.wer_target = wer_target
        self.owned: dict[int, str] = {}
        self.seen: dict[int, str] = {}
        self.owned_window = False             # one of *owned* has had a big window
        self.stores = False                   # follow a store that was running before the launch
        self.programs: frozenset = frozenset()  # the game's own program names, in lower case
        self.reached: dict[int, str] = {}
        self.wer_hits: dict[int, bool] = {}
        # Given the time (update's *now*), a dialog box with no error word in
        # its title gets popup_grace seconds first: some games show one as they
        # start (an engine's version box) that their starter answers a moment
        # later.  It is a pop-up when it is still there after that, or when it
        # went and took the game with it; one that went while the game kept
        # running is only noted in *answered*, with how long it stayed.
        self.boxes: dict[int, list] = {}   # hwnd -> [first seen, window, its program, gone at]
        self.answered: list[tuple[WinInfo, int]] = []
        self.says = says
        self.said: dict[int, str] = {}     # hwnd -> what the pop-up says

    def _read(self, w: WinInfo) -> None:
        """Read what pop-up *w* says while it is still there; again on the
        next poll while nothing was read (a box can show before its text)."""
        if self.says is not None and not self.said.get(w.hwnd):
            self.said[w.hwnd] = self.says(w)

    def named(self, w: WinInfo) -> str:
        """Pop-up *w* for a reason: its title, then what it says, as read
        while it was on screen (``'ERROR' saying "File not found"``)."""
        said = self.said.get(w.hwnd, "")
        return f"'{w.title}' {said}" if said else f"'{w.title}'"

    @property
    def pending(self) -> list[WinInfo]:
        """Dialog boxes still in their grace, on screen or gone: the game
        isn't judged before they are."""
        return [box[1] for box in self.boxes.values()]

    def ended_with(self, procs: list[ProcInfo], windows: list[WinInfo], now: float) -> list[WinInfo]:
        """RocketLauncher has ended: the boxes still in their grace that are
        why, those still on screen and those whose program ended too.  One
        that went while its program runs on was answered (a starter that
        sends Enter and quits, which RocketLauncher was waiting for), so it
        goes in :attr:`answered` instead."""
        alive = {p.pid: p.name for p in procs}
        shown = {w.hwnd for w in windows}
        why: list[WinInfo] = []
        for hwnd, (first, w, program, gone) in list(self.boxes.items()):
            if hwnd in shown or alive.get(w.pid) != program:
                why.append(w)
            else:
                self.answered.append((w, int(round((now if gone is None else gone) - first))))
                del self.boxes[hwnd]
        return why

    def _judge_boxes(self, shown: set[int], alive: dict[int, str], alive_game: dict[int, str],
                     error_windows: list[WinInfo], now: Optional[float]) -> list[WinInfo]:
        """Judge the dialog boxes whose grace is over (into *error_windows* or
        :attr:`answered`); returns those still in it that are on screen."""
        popups: list[WinInfo] = []
        for hwnd, box in list(self.boxes.items()):
            first, w, program, gone = box
            if hwnd not in shown and gone is None:
                box[3] = gone = now
            if now - first < self.grace:
                if hwnd in shown:
                    popups.append(w)
                continue
            del self.boxes[hwnd]
            if hwnd in shown:
                error_windows.append(w)  # still there
            elif alive.get(w.pid) == program or alive_game:
                self.answered.append((w, int(round(gone - first))))
            else:
                error_windows.append(w)  # it went, and took the game with it
        return popups

    def _started(self, alive: dict[int, str], children: dict[int, list[int]],
                 starts: dict[int, str]) -> dict[int, str]:
        """The new programs *starts* (PID -> name) started, and those they
        started in turn.  A start may have ended since; one still running must
        have kept its name, in case Windows gave its PID to another program."""
        found: dict[int, str] = {}
        queue = deque(pid for pid, name in starts.items() if alive.get(pid, name) == name)
        visited: set[int] = set()
        while queue:
            pid = queue.popleft()
            if pid in visited:
                continue
            visited.add(pid)
            for kid in children.get(pid, ()):
                if kid not in self.before:
                    queue.append(kid)
                    found[kid] = alive[kid]
        return found

    def _leads_here(self, alive: dict[int, str], children: dict[int, list[int]],
                    logged_pids: Iterable[int]) -> dict[int, str]:
        """The new programs that lead back to RocketLauncher though
        :meth:`update`'s walk misses them: started by one that has ended since
        (a script, a ``.bat``), or by a store RocketLauncher handed a link to."""
        starts = {pid: "" for pid in logged_pids}
        starts.update(self.reached)
        starts.update(self.owned)
        if self.stores or any(name.lower() in STORE_CLIENTS for name in self.reached.values()):
            starts.update({pid: name for pid, name in alive.items() if name.lower() in STORE_CLIENTS})
        return self._started(alive, children, starts)

    def update(self, procs: list[ProcInfo], windows: list[WinInfo],
               logged_pids: Optional[list[int]] = None, now: Optional[float] = None) -> Observation:
        alive = {p.pid: p.name for p in procs}
        children: dict[int, list[int]] = {}
        for p in procs:
            if p.pid != p.parent:
                children.setdefault(p.parent, []).append(p.pid)
        busy = False
        queue, visited = [self.rl_pid], set()
        while queue:
            pid = queue.pop()
            if pid in visited:
                continue
            visited.add(pid)
            for kid in children.get(pid, ()):
                if kid in self.before:
                    continue
                queue.append(kid)
                name = alive.get(kid, "")
                self.reached[kid] = name
                if name.lower().startswith("7z"):
                    busy = True  # still unpacking the game
                if name.lower() not in self.helpers:
                    self.owned[kid] = name
        for pid in logged_pids or ():
            name = alive.get(pid)
            if name and pid not in self.before and name.lower() not in self.helpers:
                self.owned[pid] = name

        sw, sh = self.screen
        game_windows: list[WinInfo] = []
        error_windows: list[WinInfo] = []
        boxes_shown: set[int] = set()
        leads_here: Optional[dict[int, str]] = None
        for w in windows:
            if w.pid in self.before:
                continue
            name = alive.get(w.pid)
            if name is None:
                continue
            low = name.lower()
            is_rl = w.pid == self.rl_pid
            is_wer = low == "werfault.exe"
            big = w.width >= 160 and w.height >= 120
            if (not is_rl and not is_wer and w.pid not in self.owned and big
                    and low not in self.helpers and low not in SYSTEM_PROCESSES):
                if leads_here is None:
                    leads_here = self._leads_here(alive, children, logged_pids or ())
                if w.pid in leads_here or low in self.programs:
                    self.owned[w.pid] = name
                    self.seen.pop(w.pid, None)
                else:
                    self.seen[w.pid] = name
            is_game = w.pid in self.owned or w.pid in self.seen
            if not (is_game or is_rl or is_wer):
                continue
            # The game's own name comes out first, so "Crash Bandicoot" isn't a crash.
            title = w.title
            for gn in self.game_names:
                title = re.sub(re.escape(gn), lambda _m: "", title, flags=re.I)
            small = w.width < 0.7 * sw or w.height < 0.7 * sh
            if (is_wer and w.width > 0) or (small and w.width > 0 and self.error_re.search(title)):
                self._read(w)
                error_windows.append(w)
            elif small and w.width > 0 and w.cls == "#32770":
                self._read(w)
                if now is None or self.grace <= 0:
                    error_windows.append(w)
                else:
                    box = self.boxes.setdefault(w.hwnd, [now, w, name, None])
                    box[1], box[3] = w, None
                    boxes_shown.add(w.hwnd)
            elif is_game and big:
                game_windows.append(w)
                self.owned_window = self.owned_window or w.pid in self.owned

        alive_game = {pid: n for pid, n in list(self.owned.items()) + list(self.seen.items())
                      if alive.get(pid) == n}
        popups = self._judge_boxes(boxes_shown, alive, alive_game, error_windows, now)
        watched = set(alive_game) | set(self.owned) | {self.rl_pid}
        crash = False
        for pid, name in alive.items():
            if name.lower() == "werfault.exe" and pid not in self.before:
                if pid not in self.wer_hits:
                    self.wer_hits[pid] = self.wer_target(pid) in watched
                crash = crash or self.wer_hits[pid]
        return Observation(game_windows, error_windows, alive_game, crash, busy, alive, popups)

    def left_running(self, procs: list[ProcInfo], roots: Iterable[int] = ()) -> dict[int, str]:
        """Once RocketLauncher has closed by itself: the programs the launch
        started that are still running, helpers left out.

        :meth:`update` walks down from RocketLauncher through running
        processes only, so a game whose launcher has already quit (a script,
        a ``.bat``, a program that starts another and ends) is out of its
        reach.  This walks down from every process the launch was seen to
        start, running or not, and from *roots* (PIDs RocketLauncher's log
        names).  A start that is still running must have kept its name, and
        a PID only the log names is followed once it has ended, in case
        Windows gave the PID to another program.  Programs that were running
        before the launch are never taken.  What it finds joins *owned*."""
        alive = {p.pid: p.name for p in procs}
        children: dict[int, list[int]] = {}
        for p in procs:
            if p.pid != p.parent:
                children.setdefault(p.parent, []).append(p.pid)
        starts: dict[int, str] = {self.rl_pid: ""}
        for pid in roots:
            starts.setdefault(pid, "")
        starts.update(self.reached)
        starts.update(self.owned)
        for kid, name in self._started(alive, children, starts).items():
            self.reached[kid] = name
            if name.lower() not in self.helpers:
                self.owned[kid] = name
        return {pid: name for pid, name in self.owned.items() if alive.get(pid) == name}


def _game_names(item: PlannedGame) -> list[str]:
    """The game's name and description without "(USA)"-style tags, for
    taking them out of window titles."""
    names = []
    for text in (item.game, item.description):
        base = re.sub(r"\s*[\(\[].*$", "", text or "").strip()
        if len(base) >= 3 and base not in names:
            names.append(base)
    return names


def popup_message(w: WinInfo, rl_pid: int, named: str = "") -> str:
    """The reason a pop-up gives for failing a launch; *named* is
    :meth:`LaunchWatch.named`'s, with what it says."""
    who = "RocketLauncher showed a pop-up" if w.pid == rl_pid else "Pop-up window appeared"
    return f"{who}: " + (named or f"'{w.title}'")


def popup_says(controls: list[Control], title: str = "") -> str:
    """What a pop-up says, from its controls (:func:`spindoctor._win32.control_texts`),
    for a reason.  ``saying "..."`` gives its message, then its edit boxes'
    text, each once and not its title again, on one line, in at most
    POPUP_TEXT_LIMIT characters: a long edit box is a log, so its end is
    kept, where the error is.  Its buttons follow when they say more than OK,
    Yes or No (a game's own launcher: ``with the buttons "Play" and
    "Setup"``).  "" when there is nothing to read: a box a game draws itself
    has no controls."""
    said: list[str] = []
    logs: list[str] = []
    buttons: list[str] = []
    for c in controls:
        text = " ".join(c.text.split())
        m = _CONTROL_RE.match(c.cls)
        if not text or m is None:
            continue
        kind = m.group(1).lower()
        if kind == "button":
            text = re.sub(r"&(.)", lambda amp: amp.group(1), text)  # "&Yes" -> "Yes", "&&" -> "&"
            if c.style & 0xF in _BS_PUSH and text.lower() not in _STOCK_BUTTONS and text not in buttons:
                buttons.append(text)
        elif text in said or text in logs or text.lower() == title.strip().lower():
            continue
        elif kind != "static":
            logs.append(text)
        elif c.style & 0x1F not in _SS_PICTURES:
            said.append(text)
    text = " ".join(said)
    if logs:
        log = " ".join(logs)
        room = POPUP_TEXT_LIMIT - (len(text) + 1 if text else 0)
        if len(log) > room:
            log = "…" + log[len(log) - room + 1:].lstrip() if room > 40 else ""
        text = " ".join(t for t in (text, log) if t)
    words = []
    if text:
        if len(text) > POPUP_TEXT_LIMIT:
            text = text[:POPUP_TEXT_LIMIT - 1].rstrip() + "…"
        words.append(f'saying "{text}"')
    if buttons:
        quoted = [f'"{b[:40]}"' for b in buttons[:6]]
        words.append(("with the button " if len(quoted) == 1 else "with the buttons ") + _names(quoted))
    return ", ".join(words)


def _safe_name(name: str) -> str:
    """A file name for *name*: Windows-safe, at most about 90 characters."""
    safe = win_safe_stem(name) or "_"
    if len(safe) > 90:
        digest = hashlib.md5(name.encode("utf-8")).hexdigest()[:8]  # noqa: S324 - a file name, not security
        safe = safe[:80].strip() + "~" + digest
    return safe


def _names(names: list[str]) -> str:
    """``A``, ``A and B``, ``A, B and C``; each name once."""
    names = list(dict.fromkeys(names))
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _through_pclauncher(item: PlannedGame, log: str) -> bool:
    """Whether *item* starts through PCLauncher: its plan, or RocketLauncher's *log*, says so."""
    return (item.emulator.lower() == "pclauncher"
            or re.search(r"\\Modules\\PCLauncher\\PCLauncher\.ahk", log, re.I) is not None)


def _left_running_reason(elapsed: int, names: list[str], pclauncher: bool) -> str:
    """Why a launch failed whose RocketLauncher closed with the game still running."""
    names = list(dict.fromkeys(names))
    verb = "is" if len(names) == 1 else "are"
    hint = f" (for PCLauncher, set AppWaitExe={names[0]} or FadeTitle)" if pclauncher else ""
    return (f"RocketLauncher closed after {elapsed} seconds, but {_names(names)}, which it "
            f"started, {verb} still running: RocketLauncher isn't waiting for the game{hint}")


@dataclass
class LaunchResult:
    status: str
    reason: str
    details: list[str] = field(default_factory=list)
    seconds: int = 0
    screenshot: str = ""  # relative to the run folder, with / separators
    log: str = ""
    capture: str = ""  # how the screenshot was taken


class Runner:
    """Launches one game at a time and judges it (the tester's ``Test-GameLaunch``)."""

    def __init__(self, config: Config, settings: RunSettings, platform, run_dir: Path,
                 journal: "Journal", stop_requested: Callable[[], bool] = lambda: False):
        self.settings = settings
        self.platform = platform
        self.run_dir = run_dir
        self.journal = journal
        self.stop_requested = stop_requested
        self.rl_dir = Path(config.rocketlauncher_dir)
        self.rl_exe = self.rl_dir / "RocketLauncher.exe"
        self.rl_log = self.rl_dir / "RocketLauncher.log"
        self.look = _RomLookup(self.rl_dir)
        self.screen = platform.screen_size()

    def _wer_target(self, pid: int) -> Optional[int]:
        try:
            m = _WER_TARGET_RE.search(self.platform.command_line(pid) or "")
        except OSError:
            return None
        return int(m.group(1)) if m else None

    def _popup_says(self, w: WinInfo) -> str:
        """What pop-up *w* says (:func:`popup_says`); "" when it can't be read,
        or on a platform that can't read controls."""
        read = getattr(self.platform, "control_texts", None)
        if read is None:
            return ""
        try:
            return popup_says(read(w.hwnd), w.title)
        except (OSError, ValueError):
            return ""

    def _record(self, rl_pid: int, rl_started: Optional[float], watch: Optional[LaunchWatch]) -> None:
        procs = [{"pid": rl_pid, "name": "RocketLauncher.exe", "started": rl_started}]
        for pid, name in (watch.owned.items() if watch else ()):
            procs.append({"pid": pid, "name": name, "started": self.platform.start_time(pid)})
        self.journal.data["current"]["processes"] = procs
        self.journal.save()

    def on_poll(self, proc, state: Observation, opened_at: Optional[float]) -> None:
        """Called about once a second while a game starts and runs; *opened_at*
        is when its window opened (None before that).  For subclasses."""

    def while_running(self, item: PlannedGame, proc, watch: LaunchWatch, state: Observation,
                      fails: list[str], warns: list[str]) -> tuple[Observation, bool]:
        """What to do with a game that has run ``game_seconds`` without trouble,
        before it is judged and closed.  Returns ``(state, stop requested)``.
        For subclasses (:mod:`spindoctor.gamecapture` records it here)."""
        return state, False

    def launch(self, item: PlannedGame) -> Optional[LaunchResult]:
        """Launch, judge and close *item*.  None when a stop was requested
        mid-launch: the game was closed and gets no result, so ``--resume``
        tests it again."""
        p, s = self.platform, self.settings
        fails: list[str] = []
        warns: list[str] = []
        notes: list[str] = []
        before = {pr.pid: pr.name for pr in p.list_processes()}
        t0 = p.now()
        deadline = t0 + s.launch_timeout
        current = self.journal.data["current"] = {
            "system": item.system, "game": item.game, "launch_at": t0, "processes": [],
            "start_by": deadline + s.popup_grace, "stats_system": _stats_system(self.rl_dir, item.system, item.game)}
        self.journal.save()
        try:
            proc = p.start([str(self.rl_exe), item.system, item.game], str(self.rl_dir))
        except OSError as exc:
            return LaunchResult(FAIL, f"Couldn't start RocketLauncher: {exc}")
        rl_started = p.start_time(proc.pid)
        self._record(proc.pid, rl_started, None)
        watch = LaunchWatch(proc.pid, before, s, self.screen, _game_names(item), self._wer_target,
                            self._popup_says)
        known = 0
        started = ended_early = stopped = False
        opened_at = judge_at = 0.0
        state: Optional[Observation] = None
        while True:
            p.sleep(1)
            if proc.poll() is not None:
                ended_early = True
                # It ended with a dialog box up, or just after one went: that box is why.
                fails.extend(popup_message(w, proc.pid, watch.named(w))
                             for w in watch.ended_with(p.list_processes(), p.list_windows(), p.now()))
                break
            if self.stop_requested():
                stopped = True
                break
            text = read_log(self.rl_log, since=t0)
            if not watch.stores and _through_pclauncher(item, text):
                watch.stores, watch.programs = True, self._pclauncher_programs(item)
            state = watch.update(p.list_processes(), p.list_windows(), log_pids(text), p.now())
            if len(watch.owned) != known:
                known = len(watch.owned)
                self._record(proc.pid, rl_started, watch)
            if state.error_windows:
                for w in state.error_windows:
                    msg = popup_message(w, proc.pid, watch.named(w))
                    if msg not in fails:
                        fails.append(msg)
                break
            if state.crash:
                fails.append("The emulator crashed (Windows crash report appeared)")
                break
            now = p.now()
            if state.busy and deadline < now + 10:
                deadline = now + 10  # still unpacking
                if deadline + s.popup_grace > current["start_by"]:
                    # A minute ahead, so this isn't saved every second.
                    current["start_by"] = deadline + s.popup_grace + 60
                    self.journal.save()
            # A dialog box in its grace holds off the verdict, by up to the grace time.
            boxes = bool(watch.pending) and now < (judge_at if started else deadline) + s.popup_grace
            if not started:
                if state.game_windows:
                    started, opened_at, judge_at = True, now, now + s.game_seconds
                elif now >= deadline and not boxes:
                    if state.alive_game:
                        started, opened_at, judge_at = True, now, now
                        warns.append("The emulator is running but no game window was seen")
                    else:
                        fails.append(f"Game didn't start: nothing opened within {s.launch_timeout} seconds")
                        break
            self.on_poll(proc, state, opened_at if started else None)
            if started and now >= judge_at and not boxes:
                break

        result = LaunchResult(PASS, "Opened and ran normally")
        left: dict[int, str] = {}
        if ended_early:
            elapsed, ran = int(p.now() - t0), int(p.now() - opened_at)
            left, pclauncher = self._left_running(item, watch, t0, rl_started)
            if left:
                fails.append(_left_running_reason(elapsed, list(left.values()), pclauncher))
            elif started:
                fails.append(f"Game closed by itself {ran} seconds after it opened")
            else:
                fails.append(f"Game didn't start: RocketLauncher closed after {elapsed} seconds")
        elif not stopped:
            if started and not fails and state is not None and state.game_windows:
                state, stopped = self.while_running(item, proc, watch, state, fails, warns)
            if not stopped:
                self._judge_running(item, proc, state, started, fails, warns, result)

        how = self._close(proc, watch, state, item.system)
        if how == "forced":
            warns.append("The exit key didn't close it; SpinDoctor had to force-close the emulator")
        elif how == "killed":
            warns.append("The exit key didn't close it; SpinDoctor had to force-close RocketLauncher")
        unended = self._stop_owned(watch)
        if left:
            closed = [name for pid, name in left.items() if pid not in unended]
            stuck = [name for pid, name in left.items() if pid in unended]
            if closed:
                warns.append(f"SpinDoctor closed {_names(closed)}")
            if stuck:
                warns.append(f"SpinDoctor couldn't close {_names(stuck)}; close it by hand")
        others = self._left_open(watch)
        if others:
            fix = (f"set AppWaitExe={others[0]} in the game's PCLauncher settings" if watch.stores
                   else "close it by hand")
            # With the game's own window seen, the other program is no concern of the verdict.
            (notes if watch.owned_window else warns).append(
                f"Left running: {_names(others)}, which opened during the launch. Nothing shows that the "
                f"game started it. If it is the game, {fix}")
        for pid, hit in watch.wer_hits.items():
            if hit:
                p.terminate(pid)
        if stopped:
            return None

        text = read_log(self.rl_log, since=t0)
        if text:
            rel = f"logs/{_safe_name(item.system)}/{_safe_name(item.game)}.log"
            try:
                path = self.run_dir / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
                result.log = rel
            except OSError:
                pass
        errors = log_errors(text, s.ignore_log_errors)
        if fails:
            result.status, result.reason = FAIL, fails[0]
            if ended_early and errors:
                result.reason += f". RocketLauncher said: {errors[0]}"
        else:
            if errors:
                warns.append(f"RocketLauncher logged an error: {errors[0]}")
            if warns:
                result.status, result.reason = WARN, warns[0]
        result.details = fails + warns + notes + [f"Log: {e}" for e in errors] + [
            f"A dialog box went away after {secs} s while the game kept running (not counted): {watch.named(w)}"
            for w, secs in watch.answered]
        result.seconds = int(p.now() - t0)
        return result

    def _judge_running(self, item, proc, state, started, fails, warns, result) -> None:
        """Screenshot, black screen, window in front and not responding, for a
        game that is still running at judging time.  A black screen is looked
        at again a few times (:meth:`_look_again`) before it counts."""
        p = self.platform
        if state is not None and started and not fails:
            fg = p.foreground_pid()
            if not (fg == proc.pid or fg in state.alive_game) and state.game_windows:
                p.bring_to_front(state.game_windows[0].hwnd)
                p.sleep(0.7)
                fg = p.foreground_pid()
                if not (fg == proc.pid or fg in state.alive_game):
                    warns.append("The game window was not in front")
        region = None
        if state is not None and state.game_windows:
            w = max(state.game_windows, key=lambda win: win.width * win.height)
            region = (w.left, w.top, w.width, w.height)
        shot = self._capture()
        if shot is not None:
            black = started and not fails and looks_black(shot.pixels, shot.width, shot.height, region)
            if black:
                shot, black = self._look_again(proc, shot, region)
            result.capture = shot.method
            data, ext = encode_image(shot.thumb_width, shot.thumb_height, shot.thumb)
            rel = f"screenshots/{_safe_name(item.system)}/{_safe_name(item.game)}.{ext}"
            try:
                path = self.run_dir / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                result.screenshot = rel
            except OSError:
                pass
            if black:
                warns.append("Screen looked black (the game may still be loading, "
                             "or it uses a mode screenshots cannot capture)")
        if state is not None and not fails:
            for w in state.game_windows:
                name = state.alive_game.get(w.pid)
                if name and p.is_hung(w.hwnd):
                    msg = f"{re.sub(r'(?i)[.]exe$', '', name)} stopped responding"
                    if msg not in fails:
                        fails.append(msg)

    def _capture(self) -> Optional[Shot]:
        try:
            return self.platform.capture(self.settings.screenshot_width)
        except OSError:
            return None

    def _look_again(self, proc, shot: Shot, region) -> tuple[Shot, bool]:
        """Look at a screen that looked black ``black_rechecks`` more times,
        ``black_recheck_gap`` seconds apart: a game between two scenes (a fade,
        a loading screen) is dark for a moment.  ``(the first lit shot, False)``,
        or ``(shot, True)`` when every look was black or RocketLauncher closed."""
        p, s = self.platform, self.settings
        for _ in range(max(0, s.black_rechecks)):
            p.sleep(max(0, s.black_recheck_gap))
            if proc.poll() is not None:
                break  # the next look would be at whatever is behind the game
            again = self._capture()
            if again is not None and not looks_black(again.pixels, again.width, again.height, region):
                return again, False
        return shot, True

    def _close(self, proc, watch: LaunchWatch, state: Optional[Observation], system: str) -> str:
        """Close the game with the system's exit key; force it if it won't go.
        ``closed``, ``forced`` (the emulator was ended) or ``killed`` (RocketLauncher too)."""
        p = self.platform
        if proc.poll() is not None:
            return "closed"
        key = exit_key(self.look, system)
        hs = next((pr.pid for pr in p.list_processes() if pr.name.lower() == "hyperspin.exe"), 0)
        fg = p.foreground_pid()
        in_front = fg == proc.pid or (state is not None and fg in state.alive_game)
        if not in_front and state is not None and state.game_windows:
            p.bring_to_front(state.game_windows[0].hwnd)
            p.sleep(0.5)
            fg = p.foreground_pid()
        if not hs or fg != hs:  # Esc in HyperSpin itself would open its exit menu
            p.press_keys(key.vks, key.hold_ms)
        if _wait_exit(p, proc, self.settings.close_timeout):
            return "closed"
        self._stop_owned(watch)
        if _wait_exit(p, proc, 15):
            return "forced"
        p.terminate(proc.pid)
        _wait_exit(p, proc, 5)
        return "killed"

    def _stop_owned(self, watch: LaunchWatch) -> dict[int, str]:
        """End what RocketLauncher started, checking each PID's name first in
        case Windows gave it to another program.  Returns those that
        couldn't be ended."""
        alive = {pr.pid: pr.name for pr in self.platform.list_processes()}
        unended: dict[int, str] = {}
        for pid, name in watch.owned.items():
            if alive.get(pid) == name and not self.platform.terminate(pid):
                unended[pid] = name
        return unended

    def _left_open(self, watch: LaunchWatch) -> list[str]:
        """The names in ``watch.seen`` still running a moment after the close."""
        def running() -> list[str]:
            alive = {pr.pid: pr.name for pr in self.platform.list_processes()}
            return [name for pid, name in watch.seen.items() if alive.get(pid) == name]

        if running():
            self.platform.sleep(LEFT_RUNNING_GRACE)  # a game that is still closing
        return running()

    def _pclauncher_programs(self, item: PlannedGame) -> frozenset:
        """The file names (lower case) PCLauncher's settings give for *item*."""
        module = self.look.modules_dir() / "PCLauncher" / "PCLauncher.ahk"
        names = set()
        for key in ("Application", "AppWaitExe"):
            value, _ini = self.look.module_setting(module, item.system, win_safe_stem(item.game), [item.game], key)
            name = PureWindowsPath(value.strip().strip('"')).name.lower()
            if name.endswith(".exe"):
                names.add(name)
        return frozenset(names)

    def _left_running(self, item: PlannedGame, watch: LaunchWatch, t0: float,
                      rl_started: Optional[float]) -> tuple[dict[int, str], bool]:
        """RocketLauncher closed by itself: wait a moment, then look once more
        for what the launch left running (:meth:`LaunchWatch.left_running`).
        Returns those programs, and whether the game runs through PCLauncher."""
        p = self.platform
        p.sleep(LEFT_RUNNING_GRACE)
        text = read_log(self.rl_log, since=t0)
        known = len(watch.owned)
        left = watch.left_running(p.list_processes(), log_pids(text) + waited_pids(text))
        if len(watch.owned) != known:
            self._record(watch.rl_pid, rl_started, watch)  # so a recovery closes them too
        return left, _through_pclauncher(item, text)


# ─── play statistics ──────────────────────────────────────────────────────────

def backup_stats(rl_dir: Path, folder: Path) -> Path:
    """Copy every RocketLauncher statistics file into *folder*; returns its
    ``manifest.json``, in the format ``spindoctor scrub-restore`` reads."""
    from .playtime import stat_files

    folder.mkdir(parents=True, exist_ok=True)
    files = []
    for path in stat_files(rl_dir):
        try:
            rel = path.relative_to(rl_dir)
        except ValueError:
            rel = Path(path.name)
        dest = folder / "stats" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(path.read_bytes())
        files.append({"original": str(path), "backup": str(Path("stats") / rel)})
    manifest = folder / "manifest.json"
    data = {"created": datetime.now().isoformat(timespec="seconds"),
            "rocketlauncher_dir": str(rl_dir), "files": files}
    atomic_write_bytes(manifest, json.dumps(data, indent=2).encode("utf-8"))
    return manifest


def restore_stats(rl_dir: Path, manifest: Path) -> tuple[int, int]:
    """Put the statistics files listed in *manifest* back where they differ,
    and delete statistics files that weren't there when it was written.
    Returns ``(restored, removed)``."""
    from .playtime import stat_files

    data = json.loads(manifest.read_text(encoding="utf-8"))
    folder = manifest.parent
    saved = {os.path.normcase(e["original"]): e for e in data.get("files", [])}
    restored = removed = 0
    for path in stat_files(rl_dir):
        if os.path.normcase(str(path)) not in saved:
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
    for entry in saved.values():
        target = Path(entry["original"])
        backup = (folder / entry["backup"]).read_bytes()
        try:
            if target.read_bytes() == backup:
                continue
        except OSError:
            target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(target, backup)
        restored += 1
    return restored, removed


# ─── run folders, journal and results ─────────────────────────────────────────

RESULT_FIELDS = ["System", "Game", "Status", "Reason", "Details", "Emulator", "Seconds",
                 "Screenshot", "Log", "Fix", "Doctor", "Cleaned", "Tested"]
PLAN_FIELDS = ["System", "Game", "Description", "Genre", "Emulator", "Reason", "Fix", "Doctor"]


class Journal:
    """``journal.json`` in a run folder, rewritten atomically before each step
    that changes something outside it, so :func:`recover` knows what to undo."""

    def __init__(self, path: Path, data: Optional[dict] = None):
        self.path = path
        self.data = data if data is not None else {}

    @classmethod
    def load(cls, path: Path) -> "Journal":
        try:
            return cls(path, json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return cls(path)

    def save(self) -> None:
        checkpoint(self.path, self.data)


def _write_csv(path: Path, fields: list[str], rows: list[dict], append: bool = False) -> None:
    new = not append or not path.exists()
    cut_short = not new and path.read_bytes()[-1:] not in (b"", b"\n")
    with open(path, "a" if append else "w", newline="", encoding="utf-8-sig" if new else "utf-8") as fh:
        if cut_short:
            fh.write("\r\n")
        writer = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        if new:
            writer.writeheader()
        writer.writerows(rows)


# What a power cut leaves in a file: zero bytes, or bytes that aren't text.
_NOT_TEXT = re.compile("[\0\udc80-\udcff]")


def _csv_row(text: str) -> Optional[list[str]]:
    """The fields of one CSV row, or None when *text* isn't a whole one."""
    if _NOT_TEXT.search(text) or text.count('"') % 2:
        return None
    try:
        rows = list(csv.reader(io.StringIO(text, newline="")))
    except csv.Error:
        return None
    return rows[0] if len(rows) == 1 else None


def read_csv(path: Path, damaged: Optional[list[str]] = None) -> list[dict]:
    """The rows of a run folder's CSV file.  Lines a power cut damaged are
    left out, and added to *damaged* when it is given."""
    try:
        data = path.read_bytes()
    except OSError:
        return []
    bad: list[str] = [] if damaged is None else damaged
    fields: Optional[list[str]] = None
    rows: list[dict] = []
    row_lines: list[str] = []  # of a row whose quoted text goes on
    for line in io.StringIO(data.decode("utf-8-sig", errors="surrogateescape"), newline=""):
        if not row_lines and not line.strip():
            continue
        alone = _csv_row(line)
        if fields is None:
            fields = alone or []  # without the header, no line can be read
            if alone is None:
                bad.append(line)
            continue
        if row_lines and alone is not None and len(alone) == len(fields):
            bad += row_lines  # that row was cut short, and this is the next one
            row_lines = []
        row_lines.append(line)
        values = _csv_row("".join(row_lines))
        if values is not None and len(values) == len(fields):
            rows.append(dict(zip(fields, values)))
        elif values is None and not _NOT_TEXT.search(line):
            continue
        else:
            bad += row_lines
        row_lines = []
    bad += row_lines
    return rows


def damaged_lines(count: int) -> str:
    return f"{count} damaged line{'' if count == 1 else 's'}"


def read_run(run_dir: Path) -> dict:
    try:
        return json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_run(run_dir: Path, info: dict) -> None:
    atomic_write_bytes(run_dir / "run.json", json.dumps(info, indent=2).encode("utf-8"))


def write_results_json(run_dir: Path) -> None:
    """``results.json`` and ``report.html`` from ``run.json`` and ``results.csv``."""
    from .gametest_report import write_report

    damaged: list[str] = []
    data = {"run": read_run(run_dir), "results": read_csv(run_dir / "results.csv", damaged)}
    if damaged:
        data["damaged_lines"] = len(damaged)
    atomic_write_bytes(run_dir / "results.json", json.dumps(data, indent=2).encode("utf-8"))
    write_report(run_dir, data)


def list_runs(root: Path, kind: str = "test") -> list[tuple[Path, dict]]:
    """``(run folder, run.json)`` for every run of *kind* under *root*, newest
    first.  ``generate-media record`` keeps its runs (kind "capture") in the
    same place, so one pointer and one recovery serve both."""
    if not root.is_dir():
        return []
    runs = [(d, read_run(d)) for d in root.iterdir() if (d / "run.json").is_file()]
    return sorted((r for r in runs if r[1].get("kind", "test") == kind),
                  key=lambda r: r[0].name, reverse=True)


def summarize_run(run_dir: Path, info: dict, rows: Optional[list[dict]] = None) -> dict:
    """What a run picked, and how far it got: its folder's ``name``, ``systems``
    in plan order, how many games it had to launch (``planned``), how many of
    those have a result (``tested``), ``counts`` by status, ``state`` (finished,
    interrupted, or not finished), and how many ``damaged`` lines were left
    out.  *rows* are its results when the caller has read them."""
    damaged: list[str] = []
    plan = read_csv(run_dir / "plan.csv")
    if rows is None:
        rows = read_csv(run_dir / "results.csv", damaged)
    counts: dict[str, int] = {}
    for r in rows:
        counts[r.get("Status", "")] = counts.get(r.get("Status", ""), 0) + 1
    tested = len(rows) - counts.get(SKIPPED, 0)
    return {
        "name": run_dir.name,
        "systems": list(dict.fromkeys(r["System"] for r in plan or rows if r.get("System"))),
        # A run from before plan.csv was kept has only its results to go by.
        "planned": max(tested, sum(1 for r in plan if not r.get("Reason"))),
        "tested": tested,
        "counts": counts,
        "state": ("finished" if info.get("finished") else
                  "interrupted" if info.get("interrupted") else "not finished"),
        "damaged": len(damaged),
    }


# What to try first for each way a launch goes wrong, by how its reason starts.
_FIXES = tuple((re.compile(pattern, re.I), fix) for pattern, fix in (
    (r"Couldn't start RocketLauncher",
     "Check the RocketLauncher folder in your settings, and that no virus scanner blocks RocketLauncher.exe."),
    (r"RocketLauncher showed a pop-up",
     "Put right what the pop-up says, in RocketLauncherUI. It often names a file or a folder that isn't there."),
    (r"Pop-up window appeared",
     "Start the game by hand and answer the pop-up. If it comes back every time, turn it off in the "
     "emulator's own settings."),
    (r"The emulator crashed",
     "Open the game in the emulator itself. If it crashes there too, try another copy of the game, or "
     "another version of the emulator."),
    (r"Game didn't start: nothing opened",
     "Start the game by hand. If it only takes long to load, allow more time with the test_launch_timeout "
     "setting."),
    (r"Game didn't start: RocketLauncher closed",
     "Read the RocketLauncher log of this launch: its last lines say where it gave up."),
    (r"Game closed by itself",
     "Open the game in the emulator itself to see its own message. A missing BIOS file or a bad copy of the "
     "game often does this."),
    (r"RocketLauncher closed after .* still running",
     "Tell RocketLauncher which program to wait for, in the game's module settings in RocketLauncherUI."),
    (r".* stopped responding",
     "Start the game by hand and wait. If it goes on after a while, run each game for more seconds."),
    (r"Screen looked black",
     "Look at the screenshot, then run the game for more seconds: it may still have been loading."),
    (r"The exit key didn't close it",
     "Check the exit key of this system in RocketLauncherUI, and that the emulator closes with it."),
    (r"The game window was not in front",
     "Close other programs that open windows, then test the game again."),
    (r"The emulator is running but no game window",
     "Look at the screenshot. If the game is there, it runs fine and this can be ignored."),
    (r"RocketLauncher logged an error",
     "Read the RocketLauncher log of this launch. If the game plays well, this can be ignored."),
))


def suggested_fix(row: dict) -> str:
    """What to try for a game with the result *row* (``results.csv``): the fix
    saved with it, or the usual one for its reason ("" for a game that passed)."""
    if row.get("Fix") or row.get("Status") not in (WARN, FAIL):
        return row.get("Fix") or ""
    reason = row.get("Reason") or ""
    return next((fix for pattern, fix in _FIXES if pattern.match(reason)), "")


def plan_rows(plan: Plan) -> list[dict]:
    return [{"System": g.system, "Game": g.game, "Description": g.description, "Genre": g.genre,
             "Emulator": g.emulator, "Reason": g.reason, "Fix": g.fix, "Doctor": g.doctor}
            for g in plan.games]


def plan_from_rows(rows: list[dict]) -> Plan:
    return Plan(games=[PlannedGame(r.get("System", ""), r.get("Game", ""), r.get("Description", ""),
                                   r.get("Genre", ""), r.get("Emulator", ""), r.get("Reason", ""),
                                   r.get("Fix", ""), r.get("Doctor", "")) for r in rows])


def skip_not_games(config: Config, plan: Plan, look: Optional[_RomLookup] = None) -> None:
    """Give every entry of *plan* that would launch but isn't a game
    (:mod:`spindoctor.not_games`) its reason, so it is never launched."""
    from .not_games import NotGames, not_a_game

    nag = NotGames(look or _RomLookup(Path(config.rocketlauncher_dir)))
    for g in plan.games:
        why = nag.why(g.system, g.game, g.description) if g.launch else ""
        if why:
            g.reason, g.fix = not_a_game(why), ""


def recheck(config: Config, items: list[tuple[str, str]]) -> Plan:
    """A plan for these ``(system, game)`` pairs (``--only-failed``), each
    checked again by :func:`check_game`."""
    look = _RomLookup(Path(config.rocketlauncher_dir))
    plan = Plan()
    entries: dict[str, dict] = {}
    for system, game in items:
        if system not in entries:
            entries[system] = {e.name: e for e in _wheel_entries(config, system)}
        e = entries[system].get(game)
        emu, problem, fix = check_game(look, system, game, _raw_game_names(system, config.databases_dir))
        plan.games.append(PlannedGame(system, game, e.description if e else "", e.genre if e else "",
                                      emu, problem, fix))
    skip_not_games(config, plan, look)
    from .gametest_notes import add_notes

    add_notes(config, plan.games, look)
    return plan


# ─── a whole run ──────────────────────────────────────────────────────────────

@dataclass
class RunSummary:
    run_dir: Path
    planned: int = 0
    launched: int = 0
    counts: dict[str, int] = field(default_factory=lambda: {PASS: 0, WARN: 0, FAIL: 0, SKIPPED: 0})
    finished: bool = False
    stats_restored: bool = False


def new_run_dir(root: Path) -> Path:
    path = unique_path(root / datetime.now().strftime("%Y-%m-%d_%H%M%S"))
    path.mkdir(parents=True)
    return path


def about_seconds(games: int, settings: RunSettings) -> int:
    """Roughly how long *games* launches take."""
    return games * (settings.game_seconds + 15)


def active_state() -> tuple[str, str]:
    """``("running" or "interrupted", kind)`` of the run that hasn't finished
    (kind "test", or "capture" for a recording); ``("", "")`` without one."""
    from . import _win32

    run = _testrun.active_run()
    if run is None:
        return "", ""
    kind = read_run(Path(run["run_dir"])).get("kind", "test") if run.get("run_dir") else "test"
    try:
        going = _testrun.is_going_on({p.pid for p in _win32.list_processes()}, _win32.process_start_time)
    except OSError:  # not Windows, where no game can run
        going = False
    return "running" if going else "interrupted", kind


def saved_cleanup(info: dict) -> str:
    """What the run of *info* (``run.json``) did with new files; "" when it doesn't say."""
    summary = info.get("cleanup")
    mode = info.get("cleanup_mode") or (summary.get("mode") if isinstance(summary, dict) else "")
    return mode if mode in ("report", "remove", "off") else ""


def rocketlauncher_running(platform) -> bool:
    names = {"rocketlauncher.exe", "rocketlaunchergame.exe"}
    return any(p.name.lower() in names for p in platform.list_processes())


def run_plan(
    config: Config,
    plan: Plan,
    settings: RunSettings,
    platform,
    *,
    run_dir: Optional[Path] = None,
    selection: Optional[dict] = None,
    on_result: Optional[Callable[[int, int, PlannedGame, LaunchResult, float], None]] = None,
    with_hyperspin: bool = False,
    play_intro: bool = False,
    leave_hyperspin_open: bool = False,
    on_hyperspin: Optional[Callable[[dict], None]] = None,
    cleanup: Optional[str] = None,
    runner_class: Callable[..., Runner] = Runner,
    kind: str = "test",
    run_info: Optional[dict] = None,
) -> RunSummary:
    """Launch every game of *plan* that can launch; a new run folder unless
    *run_dir* (``--resume``) is given.  The caller runs :func:`recover` first.

    *on_result* gets ``(number, total, game, result, seconds left)`` after each
    game.  Ctrl+C ends the run cleanly; the run folder then says it isn't
    finished, and ``--resume`` carries on.  So does a file in the run folder:
    ``_testrun.STOP_NOW`` closes the open game, ``STOP_AFTER_GAME`` lets it
    get its result first.

    With *with_hyperspin*, HyperSpin is opened first and its startup judged
    (:mod:`spindoctor.gametest_hyperspin`; *on_hyperspin* gets the result),
    and closed again at the end unless *leave_hyperspin_open*.

    *cleanup* (``report`` / ``remove`` / ``off``, default that of the run
    carried on, else ``test_cleanup``) decides what happens to files the games create
    (:mod:`spindoctor.gametest_cleanup`).

    *runner_class* launches the games, and *kind* and *run_info* go into
    ``run.json``, for runs that do more than judge them
    (:mod:`spindoctor.gamecapture`).

    An entry that isn't a game (:mod:`spindoctor.not_games`) is never
    launched, whatever the plan says: one from a run planned by an older
    version is skipped too."""
    from . import gametest_cleanup, gametest_hyperspin
    rl_dir = Path(config.rocketlauncher_dir)
    mode = cleanup or (saved_cleanup(read_run(run_dir)) if run_dir else "") or config.test_cleanup
    skip_not_games(config, plan)
    if run_dir is None:
        run_dir = new_run_dir(_testrun.tests_dir(config))
        _save_run(run_dir, {
            "started": datetime.now().isoformat(timespec="seconds"), "ended": "",
            "finished": False, "interrupted": False, "seconds": settings.game_seconds,
            "selection": selection or {}, "kind": kind, "cleanup_mode": mode, **(run_info or {}),
        })
        _write_csv(run_dir / "plan.csv", PLAN_FIELDS, plan_rows(plan))
        skipped = [{"System": g.system, "Game": g.game, "Status": SKIPPED, "Reason": g.reason,
                    "Emulator": g.emulator, "Fix": g.fix, "Seconds": 0, "Doctor": g.doctor,
                    "Tested": datetime.now().isoformat(sep=" ", timespec="seconds")}
                   for g in plan.games if not g.launch]
        _write_csv(run_dir / "results.csv", RESULT_FIELDS, skipped)
    summary = RunSummary(run_dir)
    damaged: list[str] = []
    rows = read_csv(run_dir / "results.csv", damaged)
    if damaged:
        shutil.copy2(run_dir / "results.csv", unique_path(run_dir / "results-damaged.csv"))
        _write_csv(run_dir / "results.csv", RESULT_FIELDS, rows)
    done = {(r["System"], r["Game"]) for r in rows}
    for r in rows:
        summary.counts[r["Status"]] = summary.counts.get(r["Status"], 0) + 1
    already = sum(1 for r in rows if r["Status"] != SKIPPED)
    remaining = [g for g in plan.to_launch if (g.system, g.game) not in done]
    summary.planned = len(plan.to_launch)

    journal = Journal(run_dir / "journal.json", {"run": run_dir.name, "current": {}})
    # A new one when resuming too: games may have been played since the run
    # stopped. The first stays, in case someone still wants it.
    manifest = backup_stats(rl_dir, unique_path(run_dir / "stats-backup"))
    journal.data["stats"] = {"manifest": str(manifest), "restored": True}
    journal.save()
    stop_file, after_file = run_dir / _testrun.STOP_NOW, run_dir / _testrun.STOP_AFTER_GAME
    for file in (stop_file, after_file):  # of the run this one carries on
        try:
            file.unlink()
        except FileNotFoundError:
            pass

    def no_more_games() -> bool:
        return stop_file.exists() or after_file.exists()

    pid = platform.worker_pid()
    _testrun.set_active(run_dir, {"pid": pid, "started": platform.start_time(pid)})
    n = 0
    cleaner = None
    try:
        if mode in ("report", "remove"):
            roots = gametest_cleanup.watched_roots(config)
            images = [platform.image_path(p.pid) for p in platform.list_processes()]
            skip = gametest_cleanup.skip_folders(config, roots, [i for i in images if i])
            cleaner = gametest_cleanup.Cleanup(config, run_dir, mode, roots, skip, since=time.time(),
                                               watcher_factory=platform.watch_folder, stop_requested=stop_file.exists)
            journal.data["cleanup"] = {"mode": mode, "roots": roots, "skip": skip, "since": cleaner.since}
            journal.save()
            if not cleaner.start(no_more_games):
                cleaner = None  # stopped before the first game, so there is nothing to look for
                journal.data["cleanup"] = {}
                journal.save()
        runner = runner_class(config, settings, platform, run_dir, journal, stop_requested=stop_file.exists)
        hs = None
        if with_hyperspin and not no_more_games():
            hs = gametest_hyperspin.start_and_check(config, settings, platform, run_dir, journal,
                                                   play_intro=play_intro, stop_requested=no_more_games)
        if hs is not None:
            info = read_run(run_dir)
            info["hyperspin"] = hs
            _save_run(run_dir, info)
            write_results_json(run_dir)
            if on_hyperspin is not None:
                on_hyperspin(hs)
        t_start = platform.now()
        for item in remaining:
            if no_more_games():
                break
            n += 1
            journal.data["stats"]["restored"] = False
            journal.save()
            result = runner.launch(item)
            restore_stats(rl_dir, manifest)
            journal.data["stats"]["restored"] = True
            journal.data["current"] = {}
            journal.save()
            cleaned = cleaner.after_game(f"{item.system} > {item.game}") if cleaner else ""
            if result is None:  # stop requested mid-launch
                break
            summary.launched += 1
            summary.counts[result.status] = summary.counts.get(result.status, 0) + 1
            _write_csv(run_dir / "results.csv", RESULT_FIELDS, [{
                "System": item.system, "Game": item.game, "Status": result.status,
                "Reason": result.reason, "Details": "\n".join(result.details),
                "Emulator": item.emulator, "Seconds": result.seconds,
                "Screenshot": result.screenshot, "Log": result.log,
                "Fix": suggested_fix({"Status": result.status, "Reason": result.reason}), "Doctor": item.doctor,
                "Cleaned": cleaned, "Tested": datetime.now().isoformat(sep=" ", timespec="seconds"),
            }], append=True)
            if on_result is not None:
                per_game = (platform.now() - t_start) / n
                on_result(already + n, len(plan.to_launch), item, result,
                          per_game * (len(remaining) - n))
            if n % 10 == 0:
                write_results_json(run_dir)
            if n < len(remaining):
                platform.sleep(settings.cooldown)
        else:
            summary.finished = True
    finally:
        if not journal.data["stats"]["restored"]:
            # Interrupted mid-launch (Ctrl+C): close what is still open first.
            _close_leftovers(platform, journal.data.get("current") or {})
            try:
                restore_stats(rl_dir, manifest)
                journal.data["stats"]["restored"] = True
                journal.data["current"] = {}
            except OSError:
                pass  # the pointer stays, so recover() tries again
            journal.save()
        hs_entry = journal.data.get("hyperspin") or {}
        if hs_entry.get("started_by_us"):
            if not leave_hyperspin_open:
                gametest_hyperspin.close(config, platform, hs_entry)
            journal.data["hyperspin"] = {}
            journal.save()
        info = read_run(run_dir)
        if cleaner is not None:
            try:
                cleaner.finish()
                info["cleanup"] = cleaner.summary()
                journal.data["cleanup"] = {}
                journal.save()
            except OSError:
                pass  # the journal still names the cleanup, so recover() sweeps again
        summary.stats_restored = journal.data["stats"]["restored"]
        info["ended"] = datetime.now().isoformat(timespec="seconds")
        info["finished"] = summary.finished
        _save_run(run_dir, info)
        write_results_json(run_dir)
        if summary.stats_restored and not (journal.data.get("cleanup") or {}):
            _testrun.clear_active()
    return summary


# ─── recovery ─────────────────────────────────────────────────────────────────

@dataclass
class RecoveryReport:
    run_dir: Path
    closed: list[str] = field(default_factory=list)
    stats_restored: tuple[int, int] = (0, 0)
    messages: list[str] = field(default_factory=list)


def _same_process(platform, alive: dict[int, ProcInfo], entry: dict) -> bool:
    """Whether the journal's *entry* (pid, name, start time) is still running
    as the same program."""
    proc = alive.get(entry.get("pid"))
    if proc is None or proc.name.lower() != str(entry.get("name", "")).lower():
        return False
    recorded = entry.get("started")
    if recorded is None:
        return True
    now = platform.start_time(proc.pid)
    return now is not None and abs(now - recorded) < 0.01


def _close_leftovers(platform, current: dict) -> list[str]:
    """End what the journal's current launch left running: the recorded
    processes, and anything they started after the launch.  Returns their names."""
    if platform is None or not current:
        return []
    procs = platform.list_processes()
    alive = {p.pid: p for p in procs}
    launch_at = current.get("launch_at") or 0
    targets: dict[int, str] = {}
    for entry in current.get("processes") or []:
        if _same_process(platform, alive, entry):
            targets[entry["pid"]] = alive[entry["pid"]].name
    if not targets and launch_at:
        # Killed between starting RocketLauncher and writing its PID down.
        for p in procs:
            if p.name.lower() == "rocketlauncher.exe":
                t = platform.start_time(p.pid)
                if t is not None and t >= launch_at - 1:
                    targets[p.pid] = p.name
    grew = True
    while grew:  # descendants started after the launch
        grew = False
        for p in procs:
            if p.parent in targets and p.pid not in targets:
                t = platform.start_time(p.pid)
                if t is not None and t >= launch_at - 1:
                    targets[p.pid] = p.name
                    grew = True
    names = []
    # The emulator first, RocketLauncher last, as a normal close does.
    for pid in sorted(targets, key=lambda k: targets[k].lower() == "rocketlauncher.exe"):
        if platform.terminate(pid):
            names.append(targets[pid])
    return names


def _cannot_recover(why: str, hint: str = "") -> _testrun.ActiveRunError:
    return _testrun.ActiveRunError(
        f"Can't finish the interrupted run: {why} RocketLauncher's play statistics may still hold a test launch. "
        f"{hint}To go on without finishing it, delete {_testrun.active_file()}.")


def _stats_system(rl_dir: Path, system: str, game: str) -> str:
    """The system RocketLauncher files *game*'s plays under: the one a
    ``System=`` in the wheel's ``Games.ini`` sends it to, else the wheel's own."""
    from .one_launch import _Sources

    try:
        return _Sources(rl_dir).resolve(system, game).system
    except OSError:
        return system


def _undo_launch(run_dir: Path, rl_dir: Path, manifest: Path, before: dict, files: list[Path],
                 current: dict, untouched: bool, report: RecoveryReport) -> None:
    """Take the interrupted launch out of the play statistics.  *before* is
    what they were when the run started, in *files*; *untouched*: they still
    were when the recovery began, so only the game it closed can have changed
    them.

    Anyone may have played since the run stopped.  Their plays stay, and when
    the launch can't be told apart from them nothing is changed."""
    from . import statsclear as sc
    from .playtime import stat_files

    if sc.read_stats(rl_dir) == before:
        report.messages.append("The play statistics are as they were before the test.")
        return
    wheel, game = current.get("system") or "", current.get("game") or ""
    system = current.get("stats_system") or _stats_system(rl_dir, wheel, game)
    launched = current.get("launch_at") or 0
    copy = backup_stats(rl_dir, unique_path(run_dir / "stats-before-recovery")).parent
    kept = f"A copy of them from before this is in {copy}."
    damaged: list[Path] = []

    def put_back() -> str:
        return (f"Damaged play statistics, put back as they were before the test: {', '.join(map(str, damaged))}. "
                "What was played since is missing from them.") if damaged else ""

    try:
        for path in [] if untouched else sc.damaged_since(files, before):
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(path, before[sc.file_key(path)])
            damaged.append(path)
    except OSError as exc:
        raise _cannot_recover(f"the play statistics couldn't be changed ({exc}).",
                              f"{put_back()} Close RocketLauncher and try again. ".lstrip()) from exc
    if damaged:
        report.messages.append(put_back())
    empty = [p for p in stat_files(rl_dir) if sc.file_key(p) not in before and not p.read_bytes().strip(b"\0 \r\n")]
    if empty:
        report.messages.append(f"Damaged play statistics that are new since the test: {', '.join(map(str, empty))}. "
                               "What was played there is gone from them.")
    played = sc.ONLY_THE_LAUNCH if untouched else sc.what_was_played(
        rl_dir, before, system, game, launched, current["start_by"])
    plan = None
    if played == sc.WITH_OTHERS:
        try:
            plan = sc.plan_stats_clear(rl_dir, sc.StatsSelection((system,), (game,)), earlier=before)
        except UnicodeError:
            plan = None
        if plan is None or plan.skipped:
            plan, played = None, sc.UNCLEAR

    if played == sc.ONLY_THE_LAUNCH:
        try:
            report.stats_restored = restore_stats(rl_dir, manifest)
        except OSError:
            pass        # the check below sees what is missing
        if sc.read_stats(rl_dir) != before:
            raise _cannot_recover("some of the play statistics couldn't be put back.",
                                  "Close RocketLauncher and try again. ")
        report.messages.append(f"Put RocketLauncher's play statistics back. {kept}")
    elif plan is not None:
        errors = sc.apply_stats_clear(plan)
        if errors:
            for c in plan.changes:      # so the next recovery finds the launch again
                try:
                    if c.path.read_bytes() == c.new_bytes:
                        atomic_write_bytes(c.path, c.old_bytes)
                except OSError:
                    pass
            raise _cannot_recover(f"the play statistics couldn't be changed ({errors[0]}).",
                                  "Close RocketLauncher and try again. ")
        report.stats_restored = (len(plan.changes), 0)
        report.messages.append(f"Took the test launch of {game} ({wheel}) out of the play statistics. "
                               f"What was played since stays. {kept}")
    else:
        which = f" of {game} ({wheel})" if game else ""
        new = [p for p in stat_files(rl_dir) if sc.file_key(p) not in before]
        if played != sc.NOT_FOUND:
            why = (f"The play statistics changed since the test stopped, and its launch{which} can't be taken out "
                   "alone, so they were left as they are.")
        elif sc.only_global_lists(rl_dir, before, system, game):
            why = (f"Games were played since the test stopped. Global Statistics.ini has those plays, so it was left "
                   f"as it is. It may still count the test launch{which}.")
        else:
            why = (f"Games were played since the test stopped, and a test launch{which} wasn't found among them, "
                   "so they were left as they are.")
        report.messages += [
            why + " To go back to those from before the test, without anything "
            f"played since, restore {manifest.parent} under Put back what a reset deleted on the Custom Wheels "
            "page, or run:",
            f'spindoctor scrub-restore "{manifest.parent}" --apply',
            (f"and delete what wasn't there then: {', '.join(map(str, new))}. " if new else "")
            + f"A copy of the current ones is in {copy}. The same command with that folder brings them back."]


def recover(config: Config, platform) -> Optional[RecoveryReport]:
    """Finish a run that didn't end (killed, crashed, power cut).  None when
    there is nothing to recover.  Raises :class:`_testrun.ActiveRunError`
    when the run is in fact still going, or when it can't be finished: the
    pointer to it then stays.

    Each step is safe to repeat: close what the run left running (only
    programs whose PID, name *and* start time match the journal, and
    HyperSpin when the run opened it), take its launch out of the play
    statistics, list the files created since it began, mark the run
    interrupted (``--resume`` carries on), and clear the pointer to it."""
    from .statsclear import file_key, read_stats

    active = _testrun.active_run()
    if active is None:
        return None
    run_dir = Path(active.get("run_dir") or "")
    worker = active.get("worker") or {}
    if platform is not None and worker.get("pid"):
        alive = {p.pid: p for p in platform.list_processes()}
        entry = {"pid": worker["pid"], "started": worker.get("started"),
                 "name": alive[worker["pid"]].name if worker["pid"] in alive else ""}
        if worker["pid"] in alive and _same_process(platform, alive, entry):
            raise _testrun.ActiveRunError(
                f"A test run is already running (process {worker['pid']}, {run_dir}).")
    if not active.get("run_dir"):
        raise _cannot_recover("the file that names it is damaged.")
    if not run_dir.is_dir():
        raise _cannot_recover(f"its folder wasn't found: {run_dir}.", "Connect its drive and try again. ")
    report = RecoveryReport(run_dir)
    journal = Journal.load(run_dir / "journal.json")
    stats = journal.data.get("stats") or {}
    if not journal.data:
        raise _cannot_recover(f"its record is missing or damaged: {journal.path}.")
    undo_launch = bool(stats) and not stats.get("restored", False)
    if undo_launch:
        manifest = Path(stats.get("manifest") or run_dir / "stats-backup" / "manifest.json")
        try:
            saved = json.loads(manifest.read_text(encoding="utf-8"))
            before = {file_key(e["original"]): (manifest.parent / e["backup"]).read_bytes() for e in saved["files"]}
            files = [Path(e["original"]) for e in saved["files"]]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise _cannot_recover(f"the play statistics from before the test can't be read ({exc}).") from exc
        rl_dir = Path(saved.get("rocketlauncher_dir") or config.rocketlauncher_dir)
        if not rl_dir.is_dir():
            raise _cannot_recover(f"the RocketLauncher folder wasn't found: {rl_dir}.",
                                  "Connect its drive and try again. ")
        untouched = read_stats(rl_dir) == before
    report.closed = _close_leftovers(platform, journal.data.get("current") or {})
    hs_entry = journal.data.get("hyperspin") or {}
    if platform is not None and hs_entry.get("started_by_us"):
        from . import gametest_hyperspin

        alive = {p.pid: p for p in platform.list_processes()}
        if hs_entry.get("pid") and _same_process(platform, alive, hs_entry):
            gametest_hyperspin.close(config, platform, hs_entry)
            report.closed.append("HyperSpin.exe")
        journal.data["hyperspin"] = {}
    if undo_launch:
        current = dict(journal.data.get("current") or {})
        # An older version didn't save it.
        current.setdefault("start_by", (current.get("launch_at") or 0) + config.test_launch_timeout)
        _undo_launch(run_dir, rl_dir, manifest, before, files, current, untouched, report)
    swept = None
    clean = journal.data.get("cleanup") or {}
    if clean.get("mode") in ("report", "remove"):
        from .gametest_cleanup import Cleanup

        # No watcher survived the kill: a full listing against the saved baseline.
        cleaner = Cleanup(config, run_dir, clean["mode"], clean.get("roots") or [],
                          clean.get("skip") or [], since=clean.get("since") or 0)
        found = cleaner.finish("recovery", list_only=True)
        swept = cleaner.summary()
        report.messages.append(
            f"Files and folders created since the test began: {found}"
            + (f", listed in {run_dir / 'cleanup.csv'}. None were removed: some may be yours." if found else "."))
    journal.data.setdefault("stats", {})["restored"] = True
    journal.data["current"] = {}
    journal.data["cleanup"] = {}
    journal.save()
    if (run_dir / "run.json").is_file():
        info = read_run(run_dir)
        if swept is not None:
            info["cleanup"] = swept
        info["interrupted"] = True
        info["ended"] = info.get("ended") or datetime.now().isoformat(timespec="seconds")
        _save_run(run_dir, info)
        damaged: list[str] = []
        read_csv(run_dir / "results.csv", damaged)
        if damaged:
            report.messages.append(f"Left out {damaged_lines(len(damaged))} in results.csv.")
        write_results_json(run_dir)
    _testrun.clear_active()
    return report
