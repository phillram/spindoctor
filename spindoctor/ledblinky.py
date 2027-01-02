"""LEDBlinky integration: controls.ini export + HyperSpin Search compatibility.

This module covers two related concerns:

**1. controls.ini / colors.ini export and audit (merge-then-fill).**

   - Read existing ``<ledblinky_dir>/controls.ini`` and ``colors.ini``
     (community-maintained, trusted).
   - For ROMs not covered there, take the entry from SpinDoctor's LEDBlinky
     library (see :mod:`spindoctor.ledblinky_library`) or synthesize it from
     ``mame -listxml <rom>`` output.
   - Insert the new sections into the existing files, leaving every
     existing entry exactly as it was.
   - ``parse_listxml`` is reused by ``audit.py`` to flag ROMs that lack
     control metadata.

**2. HyperSpin Search special-menu compatibility (:func:`scan` / :func:`apply_fix`).**

   LedBlinky process hooks (``Start_Hyperspin_Process`` /
   ``Exit_Hyperspin_Process`` lines that start or stop ``LEDBlinky.exe``)
   in a Search, Genre or Favorites menu's ``Settings.ini`` fire when the
   overlay opens or closes. :func:`scan` finds them read-only;
   :func:`apply_fix` comments them out, honoring the standard
   ``output_base`` / ``dry_run`` / ``backup`` conventions used elsewhere
   in SpinDoctor.

   Neither looks for, or adds, an entry for these menus in
   ``LEDBlinkyControls.xml``. LedBlinky reads that file's
   ``<emulator emuname>`` sections (games are their ``<controlGroup
   groupName>``) and ``<frontEnd>`` sections, never a ``<game>`` element,
   and HyperSpin doesn't call LedBlinky when these menus open, so no entry
   is needed and a ``<game name="Search">`` stub changes nothing.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import os
import random as _random
import re
import shutil
import subprocess
import sys
import threading
import xml.etree.ElementTree as ET
import xml.sax.saxutils as _xml_saxutils
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache, partial
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterable, Iterator, Optional

from ._text import read_editable_text as _read_editable_text, write_windows_text as _write_windows_text
from ._utils import atomic_write_bytes
from .config import CONFIG_DIR, Config

if TYPE_CHECKING:
    from .ledblinky_library import Library, RawIni, WheelScope

# Hide the console window when ``subprocess.run`` launches MAME from
# the GUI on Windows. Without this, every ``audit`` / ``controls
# export`` run pops a black ``cmd.exe`` window that flashes for the
# duration of ``mame -listxml`` (can be many seconds for a full set).
# 0 on non-Windows so the flag is harmless to pass on macOS / Linux.
_CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0



LISTXML_CACHE_DIR = CONFIG_DIR / "mame_listxml_cache"

# Parsed -listxml per MAME build (name, size and date of the program), so one
# ``audit --all`` parses each dump once instead of once per MAME-ish system,
# and copies of one build in several emulator folders share it. The lock keeps
# two threads from running MAME for the same dump.
_listxml_memo: dict = {}
_listxml_lock = threading.Lock()

# ─── data shapes ───────────────────────────────────────────────────────────────


@dataclass
class ControlInfo:
    """Per-ROM control summary derived from MAME -listxml."""
    rom_name: str
    description: str = ""
    num_players: int = 1
    num_buttons: int = 0
    control_types: list[str] = field(default_factory=list)  # e.g. ['joy', 'button']
    has_input: bool = False
    raw_input: list[dict] = field(default_factory=list)
    cloneof: str = ""   # parent ROM, from the machine's ``cloneof`` attribute
    sourcefile: str = ""   # driver source, from the machine's ``sourcefile`` attribute


@dataclass
class IniSection:
    """A free-form INI section: name + list of (key, value) pairs preserving order."""
    name: str
    lines: list[str] = field(default_factory=list)


# ─── INI parser (preserves line order, comments) ──────────────────────────────


_SECTION_RE = re.compile(r"^\s*\[(?P<name>[^\]]+)\]\s*$")


def parse_ini_sections(path: Path, *, warnings: "list[str] | None" = None) -> dict[str, IniSection]:
    """Parse an INI-style file into ``{section_name: IniSection}``.

    Section names are case-preserved.  Lines (including blank/comment lines)
    inside each section are kept verbatim so that round-tripping a section
    is byte-identical.
    """
    if not path.exists():
        return {}
    sections: dict[str, IniSection] = {}
    current: Optional[IniSection] = None
    try:
        text = _read_editable_text(path)
    except OSError as exc:
        if warnings is not None:
            warnings.append(
                f"Could not read LEDBlinky INI {path}: {type(exc).__name__}: {exc}"
            )
        return {}
    for line in text.splitlines():
        m = _SECTION_RE.match(line)
        if m:
            name = m.group("name").strip()
            current = IniSection(name=name)
            sections[name] = current
        elif current is not None:
            current.lines.append(line)
    return sections


def parse_existing_controls_ini(
    path: Path,
    *,
    warnings: "list[str] | None" = None,
) -> dict[str, IniSection]:
    """Return ``{rom_name: IniSection}`` from an existing LEDBlinky controls.ini."""
    return parse_ini_sections(path, warnings=warnings)


def parse_existing_colors_ini(
    path: Path,
    *,
    warnings: "list[str] | None" = None,
) -> dict[str, IniSection]:
    """Return ``{rom_name: IniSection}`` from an existing LEDBlinky colors.ini."""
    return parse_ini_sections(path, warnings=warnings)


# ─── MAME -listxml ─────────────────────────────────────────────────────────────


def run_mame_listxml(
    mame_executable: str,
    rom_filter: Optional[Iterable[str]] = None,
    cache_path: Optional[Path] = None,
) -> bytes:
    """Run ``mame -listxml`` and return raw XML bytes.

    If ``cache_path`` is provided and is current for the MAME binary
    (:func:`_listxml_cache_matches`), the cached XML is returned instead.
    """
    # Resolve a bare "mame" through PATH: Path("mame").exists() is False, which
    # would make any cache look fresh forever.
    mame_path = Path(_resolved_mame_path(mame_executable))
    if cache_path is not None and _listxml_cache_matches(cache_path, mame_path):
        return cache_path.read_bytes()
    stamp = _listxml_stamp(mame_path)   # the program about to run

    cmd = [mame_executable, "-listxml"]
    if rom_filter:
        cmd.extend(rom_filter)

    try:
        proc = subprocess.run(
            cmd, capture_output=True, check=False, timeout=300,
            creationflags=_CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        # OSError covers more than a missing file: access denied, "not a valid
        # Win32 application" and "requires elevation" all stop MAME starting.
        raise RuntimeError(f"Failed to run MAME ({mame_executable}): {e}") from e

    if proc.returncode != 0 and not proc.stdout:
        raise RuntimeError(
            f"mame -listxml failed (rc={proc.returncode}): "
            f"{proc.stderr.decode('utf-8', errors='replace')[:200]}"
        )

    # A MAME that crashed part-way leaves a truncated dump; use what there is
    # this time, but don't cache it as fresh.
    if cache_path is not None and proc.returncode == 0:
        _write_listxml_cache(cache_path, proc.stdout + stamp)

    return proc.stdout


# A cached dump ends with this XML comment: the size and date of the program
# that wrote it.
_LISTXML_STAMP_RE = re.compile(rb"<!-- spindoctor: program size=\d+ date=\d+ -->\s*\Z")


def _listxml_stamp(program: Path) -> bytes:
    """The comment that ties a cached dump to *program* as it is now (b"" if it's missing)."""
    try:
        st = program.stat()
    except OSError:
        return b""
    return b"\n<!-- spindoctor: program size=%d date=%d -->\n" % (st.st_size, st.st_mtime_ns)


def _listxml_cache_matches(cache: Path, program: Path) -> bool:
    """Whether *cache* holds the list of *program* as it is now.

    A new MAME build keeps the date it was made, which can be older than the
    cache, so the dates alone can't tell an upgrade. Dumps cached before they
    were stamped only have the dates to go by. Without the program, any cache
    is the best there is.
    """
    try:
        cached = cache.stat()
        if not program.exists():
            return True
        with open(cache, "rb") as fh:
            fh.seek(max(0, cached.st_size - 200))
            stamp = _LISTXML_STAMP_RE.search(fh.read())
        if stamp:
            return stamp.group(0).strip() == _listxml_stamp(program).strip()
        return cached.st_mtime >= program.stat().st_mtime
    except OSError:
        return False


def listxml_cache_current(program: str) -> bool:
    """Whether *program*'s ``-listxml`` is cached and came from the file it is now."""
    return _listxml_cache_matches(listxml_cache_path(program), Path(_resolved_mame_path(program)))


def _write_listxml_cache(cache_path: Path, data: bytes) -> None:
    """Write the dump through a temp file + rename.

    Every system and every SpinDoctor process shares one cache file per MAME
    binary, so a half-written dump must never land under the real name. The
    cache is only a speed-up: if it can't be written, the caller still has
    the data.
    """
    tmp = cache_path.with_name(f"{cache_path.name}.{os.getpid()}.tmp")
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(data)
        os.replace(str(tmp), str(cache_path))
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


def _resolved_mame_path(mame_executable: str) -> str:
    """Absolute, symlink-free, case-normalized path of the MAME binary.

    A bare command name (``mame``) is looked up on ``PATH`` first, and kept
    as-is if it isn't there, so the result doesn't depend on the current
    directory.
    """
    exe = mame_executable
    if not os.path.dirname(exe):
        exe = shutil.which(exe) or exe
    if os.path.dirname(exe):
        exe = os.path.realpath(exe)
    return os.path.normcase(exe)


def listxml_cache_path(mame_executable: str) -> Path:
    """Cache file for *mame_executable*'s ``-listxml`` dump.

    The dump depends only on the binary, so there is one file per MAME
    executable, shared by every system: ``<exe stem>-<hash>.xml``, where the
    hash is 8 hex digits of the resolved path. Two MAME installs with the
    same file name (``MAME\\mame.exe``, ``MAME (gun)\\mame.exe``) get
    separate files.
    """
    resolved = _resolved_mame_path(mame_executable)
    digest = hashlib.sha1(resolved.encode("utf-8", errors="replace")).hexdigest()[:8]
    stem = _safe(os.path.splitext(os.path.basename(resolved))[0])
    return LISTXML_CACHE_DIR / f"{stem}-{digest}.xml"


# What parse_listxml reads of a -listxml: each machine's start and end tags,
# its description and its input with the controls. Picked out before parsing,
# the rest (ROMs, chips, DIP switches, slots...: most of the file) costs
# nothing to build. A "<" can't appear unescaped in text or attributes.
_LISTXML_READ = re.compile(
    rb"<(?:machine|game)\b[^>]*>|</(?:machine|game)>|<description>[^<]*</description>"
    rb"|<input\b[^>]*/>|<input\b[^>]*>.*?</input>",
    re.S,
)
_XML_DECLARATION = re.compile(rb"\s*<\?xml[^>]*\?>")


def _listxml_read_parts(xml_bytes: bytes) -> bytes:
    """*xml_bytes* with only what parse_listxml reads, in one ``<mame>``."""
    head = _XML_DECLARATION.match(xml_bytes)
    return ((head.group(0) if head else b"") + b"<mame>"
            + b"".join(_LISTXML_READ.findall(xml_bytes)) + b"</mame>")


def parse_listxml(
    xml_bytes: bytes,
    *,
    warnings: "list[str] | None" = None,
) -> dict[str, ControlInfo]:
    """Parse MAME ``-listxml`` output into ``{rom_name: ControlInfo}``.

    Builds before 0.162 (HBMAME 0.160, MESS 0.160) write ``<game>`` for
    ``<machine>``, and builds before about 0.171 give the button count once,
    on ``<input buttons=…>``, with no ``player`` per control: those controls
    are given to each of the game's players, with that button count, as
    newer builds list them."""
    if not xml_bytes:
        return {}
    try:
        try:
            root = ET.fromstring(_listxml_read_parts(xml_bytes))
        except ET.ParseError:
            root = ET.fromstring(xml_bytes)  # as written, so the error is the file's own
    except ET.ParseError as exc:
        if warnings is not None:
            warnings.append(
                f"Could not parse MAME -listxml output: {exc} — "
                "LEDBlinky and audit MAME control data will be unavailable. "
                "Try deleting the listxml cache and re-running."
            )
        return {}

    out: dict[str, ControlInfo] = {}
    for machine in itertools.chain(root.iter("machine"), root.iter("game")):
        name = machine.get("name") or ""
        if not name:
            continue
        desc_el = machine.find("description")
        info = ControlInfo(
            rom_name=name,
            description=(desc_el.text or "") if desc_el is not None else "",
            cloneof=machine.get("cloneof") or "",
            sourcefile=machine.get("sourcefile") or "",
        )
        input_el = machine.find("input")
        if input_el is not None:
            info.has_input = True
            try:
                info.num_players = int(input_el.get("players") or "1")
            except ValueError:
                info.num_players = 1
            try:
                buttons = int(input_el.get("buttons") or "0")
            except ValueError:
                buttons = 0
            controls = input_el.findall("control")
            old_style = not any(c.get("player") or c.get("buttons") for c in controls)
            for ctrl in controls:
                ctype = (ctrl.get("type") or "").strip()
                if ctype:
                    info.control_types.append(ctype)
                try:
                    btns = int(ctrl.get("buttons") or "0")
                except ValueError:
                    btns = 0
                buttons = max(buttons, btns)
                if not old_style:
                    info.raw_input.append({
                        "type": ctype,
                        "player": ctrl.get("player") or "",
                        "buttons": ctrl.get("buttons") or "",
                        "ways": ctrl.get("ways") or "",
                    })
            if old_style and (controls or buttons):
                per_game = str(buttons) if buttons else ""
                for player in range(1, max(info.num_players, 1) + 1):
                    for ctrl in controls or [None]:
                        info.raw_input.append({
                            "type": (ctrl.get("type") or "").strip() if ctrl is not None else "",
                            "player": str(player),
                            "buttons": per_game,
                            "ways": (ctrl.get("ways") or "") if ctrl is not None else "",
                        })
            info.num_buttons = buttons
        out[name] = info
    return out


def _uses_rl_mame_builds(config: Config, system_name: str) -> bool:
    """RocketLauncher picks the MAME build for *system_name*'s games (not a
    MESS console wheel, whose games are software for one machine)."""
    if not (system_name and config.rocketlauncher_dir and Path(config.rocketlauncher_dir).is_dir()):
        return False
    from .ledblinky_profiles import MESS_DRIVERS, MESS_PER_GAME_DRIVER

    return system_name not in MESS_DRIVERS and system_name not in MESS_PER_GAME_DRIVER


def _mame_launcher_program(rl, emulator: str, system_name: str) -> str:
    """The program of RocketLauncher emulator *emulator* (as *system_name*
    reads it) when it is a MAME, HBMAME or Zinc build that exists, else ""."""
    from .ledblinky_library import _MAME_NAMED_EXES

    launcher = rl.launcher(emulator.strip(), system_name)
    if launcher and launcher.folder is not None and launcher.exe.lower().startswith(_MAME_NAMED_EXES):
        program = os.path.normpath(str(launcher.folder / launcher.exe))
        if os.path.isfile(program):
            return program
    return ""


def mame_program_for(config: Config, system_name: str, rl=None, game: str = "") -> str:
    """The MAME-family program *system_name*'s games run on, or *game*'s.

    A wheel whose RocketLauncher default emulator is a MAME, HBMAME or Zinc
    program (``MAME (237)\\mame64.exe``, ``HBMAME\\hbmame64.exe``) gets that
    program; anything else, or no RocketLauncher, gets ``mame_executable``.
    With *game*, its own ``Emulator=`` (and ``System=``) in the wheel's
    ``Games.ini`` comes first, as RocketLauncher reads it (a Golden Tee
    game on its own MAME 0.165). Each build knows its own games, so checking
    an HBMAME wheel against MAME's list would miss them. *rl* is a shared
    :class:`~spindoctor.ledblinky_profiles.RocketLauncherIndex`.
    """
    main = config.mame_executable or ""
    if not _uses_rl_mame_builds(config, system_name):
        return main
    from .ledblinky_profiles import RocketLauncherIndex

    rl = rl or RocketLauncherIndex(config)
    if game:
        emulator, other = rl.game_override(system_name, game)
        reads = other.strip() or system_name
        emulator = emulator.strip() or (rl.default_emulator(reads) if other.strip() else "")
        if emulator:
            program = _mame_launcher_program(rl, emulator, reads)
            if program:
                return program
    return _mame_launcher_program(rl, rl.default_emulator(system_name), system_name) or main


def mame_game_programs(config: Config, system_name: str, rl=None) -> dict[str, str]:
    """Games of *system_name* that ``Games.ini`` runs on another MAME-family
    build than the wheel's: game name -> program."""
    if not _uses_rl_mame_builds(config, system_name):
        return {}
    from .ledblinky_profiles import RocketLauncherIndex

    rl = rl or RocketLauncherIndex(config)
    wheel = _resolved_mame_path(mame_program_for(config, system_name, rl))
    out: dict[str, str] = {}
    for game in rl.game_overrides(system_name):
        program = mame_program_for(config, system_name, rl, game)
        if program and _resolved_mame_path(program) != wheel:
            out[game] = program
    return out


def mame_programs(config: Config) -> list[str]:
    """Every MAME-family program a wheel runs on: ``mame_executable`` first,
    then each other program a wheel's default emulator uses, then the builds
    single games run on (``Games.ini`` ``Emulator=``)."""
    out = [config.mame_executable] if config.mame_executable else []
    if not (config.rocketlauncher_dir and Path(config.rocketlauncher_dir).is_dir() and config.hyperspin_dir):
        return out
    from .ledblinky_profiles import RocketLauncherIndex

    rl = RocketLauncherIndex(config)
    try:
        wheels = sorted(p.name for p in config.databases_dir.iterdir() if p.is_dir())
    except OSError:
        return out
    seen = {_resolved_mame_path(p) for p in out}
    for wheel in wheels:
        program = mame_program_for(config, wheel, rl)
        if program and _resolved_mame_path(program) not in seen:
            seen.add(_resolved_mame_path(program))
            out.append(program)
    for wheel in wheels:
        for program in sorted(set(mame_game_programs(config, wheel, rl).values())):
            if _resolved_mame_path(program) not in seen:
                seen.add(_resolved_mame_path(program))
                out.append(program)
    return out


_LISTXML_BUILD_RE = re.compile(rb"<\w+ build=\"([^\"]*)\"")


def _cached_listxml_build(program: str) -> bytes:
    """The ``build="…"`` its cached ``-listxml`` names (after MAME's DTD,
    in the first few KB), or b"" without a cache."""
    try:
        with open(listxml_cache_path(program), "rb") as fh:
            match = _LISTXML_BUILD_RE.search(fh.read(65536))
    except OSError:
        return b""
    return match.group(1) if match else b""


def _program_identity(program: str):
    """Copies of one MAME build in several emulator folders (same name, size,
    date and cached build) are parsed once. The build its cached list names
    keeps two builds apart that happen to share the rest."""
    resolved = _resolved_mame_path(program)
    try:
        st = os.stat(resolved)
    except OSError:
        return (resolved, None)
    return (os.path.basename(resolved), st.st_size, st.st_mtime_ns, _cached_listxml_build(program))


def load_listxml_for_program(
    config: Config,
    program: str,
    system_name: str = "MAME",
    *,
    warnings: "list[str] | None" = None,
) -> dict[str, ControlInfo]:
    """``-listxml`` of *program*, parsed: from the cache (one file per program,
    see :func:`listxml_cache_path`) while that is current, else by
    running it. *system_name* is for messages. Parsed results stay in memory
    for the run, shared between copies of one build. Callers must not modify
    the returned dict; ``{}`` when *program* is empty or fails."""
    if not program:
        return {}
    key = _program_identity(program)
    with _listxml_lock:
        memo = _listxml_memo.get(key)
        if memo is not None:
            return memo
        try:
            xml_bytes = run_mame_listxml(program, cache_path=listxml_cache_path(program))
        except RuntimeError as exc:
            if warnings is not None:
                warnings.append(
                    f"MAME -listxml failed for {system_name}: {exc} — "
                    "LEDBlinky control data will be unavailable."
                )
            return {}
        info = parse_listxml(xml_bytes, warnings=warnings)
        # Failures and empty dumps aren't kept, so the next call retries
        # and reports them again. Keyed by the build just written.
        if info:
            _listxml_memo[_program_identity(program)] = info
        return info


def load_cached_listxml(program: str) -> dict[str, ControlInfo]:
    """*program*'s parsed ``-listxml`` from its fresh cache, or ``{}``; never
    runs MAME. Shares the parsed lists :func:`load_listxml_for_program` keeps,
    so a run reads each build's list once."""
    if not program:
        return {}
    key = _program_identity(program)
    with _listxml_lock:
        memo = _listxml_memo.get(key)
        if memo is not None:
            return memo
        if not listxml_cache_current(program):
            return {}
        try:
            info = parse_listxml(listxml_cache_path(program).read_bytes())
        except OSError:
            return {}
        if info:
            _listxml_memo[key] = info
        return info


def load_listxml_for_system(
    config: Config,
    system_name: str,
    *,
    warnings: "list[str] | None" = None,
) -> dict[str, ControlInfo]:
    """MAME's data for the games of *system_name*: the ``-listxml`` of the
    program that wheel runs on (:func:`mame_program_for`), else of
    ``mame_executable``. A game ``Games.ini`` runs on another build gets
    that build's entry (and its parent's, if the wheel's build lacks it).
    Returns an empty dict (silently) if MAME is not configured. Callers must
    not modify the returned dict.
    """
    from .ledblinky_profiles import RocketLauncherIndex

    rl = RocketLauncherIndex(config) if _uses_rl_mame_builds(config, system_name) else None
    base = load_listxml_for_program(config, mame_program_for(config, system_name, rl),
                                    system_name, warnings=warnings)
    per_game = mame_game_programs(config, system_name, rl) if rl is not None else {}
    if not per_game:
        return base
    merged = dict(base)
    for game, program in per_game.items():
        other = load_listxml_for_program(config, program, system_name, warnings=warnings)
        info = other.get(game) or other.get(game.lower())
        if info is None:
            continue
        merged[info.rom_name] = info
        if info.cloneof and info.cloneof not in merged and info.cloneof in other:
            merged[info.cloneof] = other[info.cloneof]
    return merged


def load_listxml_all(
    config: Config,
    *,
    warnings: "list[str] | None" = None,
) -> dict[str, ControlInfo]:
    """MAME's data for every wheel: the ``-listxml`` of each program in
    :func:`mame_programs`, merged. Where two builds both know a game,
    ``mame_executable``'s entry wins, then the first wheel's program."""
    programs = mame_programs(config)
    if len(programs) <= 1:
        return load_listxml_for_program(config, programs[0] if programs else "", warnings=warnings)
    merged: dict[str, ControlInfo] = {}
    for program in programs:
        for name, info in load_listxml_for_program(config, program, warnings=warnings).items():
            merged.setdefault(name, info)
    return merged


# ─── synthesis from -listxml ───────────────────────────────────────────────────


def synth_controls_section(info: ControlInfo) -> IniSection:
    """Build a controls.ini section from a ControlInfo.

    Uses LedBlinky's runtime key naming convention so the file is read
    correctly at game launch.  Each key is a recognized LedBlinky control
    name; LedBlinky treats any unknown key as a literal control identifier,
    so using the wrong names (e.g. ``P1_NUMBUTTONS``) would silently break
    LED mapping for the affected ROM.

    Output format::

        [<rom>]
        numPlayers=<n>
        alternating=0
        P<i>_BUTTON1=1
        P<i>_BUTTON2=1
        ...
        P<i>_JOYSTICK=1   (if the player has a joystick/stick input)
        P<i>_START=1
        P<i>_COIN=1

    ``numPlayers`` and ``alternating`` are metadata keys that LedBlinky
    recognizes as such; they are not treated as control names.  Start and
    Coin entries are always written for every player present.  The key
    pattern matches ``synth_colors_section`` so that Colors.ini entries
    and Controls.ini entries refer to the same identifiers.

    Note: ``alternating`` is always written as ``0`` because MAME
    ``-listxml`` does not expose an alternating flag; this matches the
    behavior of LedBlinky's own Controls Editor for MAME games.
    """
    # JOYSTICK_TYPES covers every MAME control type that maps to P{n}_JOYSTICK
    # in LedBlinky's naming convention (directional / analog stick inputs).
    _JOYSTICK_TYPES = frozenset({"joy", "doublejoy", "stick", "positional"})

    lines = [
        f"numPlayers={info.num_players}",
        "alternating=0",
    ]

    # Per-player rollup: track button count and whether a joystick is present.
    by_player: dict[str, dict] = {}
    for ctrl in info.raw_input:
        pid = ctrl.get("player") or "1"
        slot = by_player.setdefault(pid, {"buttons": 0, "has_joystick": False})
        try:
            slot["buttons"] = max(slot["buttons"], int(ctrl.get("buttons") or "0"))
        except ValueError:
            pass
        if (ctrl.get("type") or "").lower() in _JOYSTICK_TYPES:
            slot["has_joystick"] = True

    if not by_player and info.has_input:
        has_joy = any(ct.lower() in _JOYSTICK_TYPES for ct in info.control_types)
        by_player["1"] = {"buttons": info.num_buttons, "has_joystick": has_joy}

    for pid in sorted(by_player.keys()):
        slot = by_player[pid]
        for i in range(1, slot["buttons"] + 1):
            lines.append(f"P{pid}_BUTTON{i}=1")
        if slot["has_joystick"]:
            lines.append(f"P{pid}_JOYSTICK=1")
        lines.append(f"P{pid}_START=1")
        lines.append(f"P{pid}_COIN=1")

    return IniSection(name=info.rom_name, lines=lines)


def synth_colors_section(
    info: ControlInfo,
    palette: dict[str, str],
    named_palette: "Optional[list]" = None,
    name_color: "Optional[Callable[[str], str]]" = None,
) -> IniSection:
    """Build a Colors.ini section for *info* using the configured default palette.

    When *named_palette* (a list of :class:`ColorEntry`) is supplied the
    output uses LedBlinky's native **named** format::

        P1_BUTTON1=Red
        P1_JOYSTICK=White
        P1_START=White
        P1_COIN=Orange

    When *named_palette* is ``None`` the legacy hex format is used instead
    (``ledcolor1=FF0000``, ``joystick=FFFFFF``, …).  The legacy format is not
    readable by LedBlinky itself; callers should always provide *named_palette*
    when ``Color-RGB.ini`` is available.

    *name_color* is *named_palette*'s :func:`_color_namer`, from a caller that
    builds many games' sections.
    """
    if name_color is None and named_palette is not None:
        name_color = _color_namer(named_palette)
    lines = []
    n = info.num_buttons or 6
    for i in range(1, n + 1):
        key = f"button{i}"
        hex_color = palette.get(key) or palette.get(f"button{((i - 1) % 6) + 1}", "FFFFFF")
        if name_color is not None:
            lines.append(f"P1_BUTTON{i}={name_color(hex_color)}")
        else:
            lines.append(f"ledcolor{i}={hex_color}")
    for old_key, new_key in (("joystick", "P1_JOYSTICK"), ("start", "P1_START"), ("coin", "P1_COIN")):
        if old_key in palette:
            hex_color = palette[old_key]
            if name_color is not None:
                lines.append(f"{new_key}={name_color(hex_color)}")
            else:
                lines.append(f"{old_key}={hex_color}")
    return IniSection(name=info.rom_name, lines=lines)


# ─── merge + emit ──────────────────────────────────────────────────────────────


def _backup(path: Path, backup_dir: Optional[Path] = None, before: str = "") -> Optional[Path]:
    """Create a timestamped backup of *path*.

    When *backup_dir* is provided the backup is written to
    ``backup_dir / "LEDBlinky" / "<filename>.<stamp>.bak"`` (the subdirectory
    is created on demand).  When omitted the backup sits next to the source
    file as before.

    *before* says what is about to change the file, for :func:`undo_entries`.
    """
    if not path.exists():
        return None
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    if backup_dir:
        dest_dir = backup_dir / "LEDBlinky"
        dest_dir.mkdir(parents=True, exist_ok=True)
        backup = dest_dir / f"{path.name}.{stamp}.bak"
    else:
        backup = path.with_suffix(path.suffix + f".{stamp}.bak")
    from ._utils import unique_path
    backup = unique_path(backup)
    shutil.copy2(path, backup)
    _note_copy(path, backup, stamp, before)
    return backup


def _config_backup_dir(config: "Config") -> Optional[Path]:
    """Return ``Path(config.backup_dir)`` when configured, else ``None``."""
    return Path(config.backup_dir) if getattr(config, "backup_dir", None) else None


# ─── undo: the automatic copies, and what each was made before ────────────────

#: SpinDoctor's record beside its copies: per copy, the file it is ``of``, what
#: it was made ``before``, and the ``change`` that made it. One change can copy
#: several files, which are only right together.
COPIES_RECORD = "spindoctor-copies.json"


@dataclass
class _Change:
    before: str
    id: str = ""


_change: "ContextVar[Optional[_Change]]" = ContextVar("ledblinky_change", default=None)


@contextmanager
def one_change(before: str) -> "Iterator[None]":
    """Copies made inside are one entry of :func:`undo_entries`, made before *before*.

    Inside another one this does nothing: setting up the lights is one change,
    however many steps it takes."""
    if _change.get() is not None:
        yield
        return
    token = _change.set(_Change(before))
    try:
        yield
    finally:
        _change.reset(token)


def _read_copies_record(folder: Path) -> "dict[str, dict[str, str]]":
    try:
        copies = json.loads((folder / COPIES_RECORD).read_text(encoding="utf-8"))["copies"]
        return {name: {key: str(note[key]) for key in ("of", "before", "change")} for name, note in copies.items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def _note_copy(path: Path, backup: Path, stamp: str, before: str) -> None:
    change = _change.get() or _Change(before)
    notes = {name: note for name, note in _read_copies_record(backup.parent).items()
             if (backup.parent / name).exists()}
    if not change.id:
        taken = {note["change"] for note in notes.values()}
        change.id = next(i for i in itertools.chain([stamp], (f"{stamp}_{n}" for n in itertools.count(2)))
                         if i not in taken)
    notes[backup.name] = {"of": str(path), "before": change.before, "change": change.id}
    try:
        atomic_write_bytes(backup.parent / COPIES_RECORD, json.dumps({"copies": notes}, indent=1).encode("utf-8"))
    except OSError:
        pass        # the copy itself is there; the list then shows it with its time only


def _scope_text(system: "Optional[str]", games: "Iterable[str]" = ()) -> str:
    games = list(games)
    if games:
        return games[0] if len(games) == 1 else f"{len(games)} games"
    return (system or "every wheel").replace("_", " ")


def short_time(when: datetime) -> str:
    """``1 Jan 14:20``, with the year when it isn't this one."""
    year = f" {when.year}" if when.year != datetime.now().year else ""
    return f"{when.day} {when:%b}{year} {when:%H:%M}"


@dataclass
class UndoEntry:
    """One change's automatic copies, newest first in :func:`undo_entries`."""

    id: str
    when: datetime
    before: str = ""     # "" when an older version made the copy
    #: (the file, its copy)
    files: "list[tuple[Path, Path]]" = field(default_factory=list)

    @property
    def time(self) -> str:
        return short_time(self.when)

    @property
    def title(self) -> str:
        """``1 Jan 14:20, before "One color"``; an older copy has its time and its file's name."""
        return f'{self.time}, before "{self.before}"' if self.before else f"{self.time} ({self.files[0][0].name})"


def _files_with_copies(config: Config) -> "list[Path]":
    """Every file the commands here change and copy first."""
    files: "list[Path]" = []
    if config.ledblinky_dir:
        led = Path(config.ledblinky_dir)
        files = [led / CONTROLS_XML_NAME, ledblinky_file(led, COLORS_INI_NAME), ledblinky_file(led, CONTROLS_INI_NAME),
                 led / COLOR_RGB_NAME, led / "Settings.ini"]
    menus = (_menu_ini_path(config, menu) for menu in SEARCH_MENU_NAMES)
    return files + [path for path in menus if path is not None]


def _is_of(note: "dict[str, str]", path: Path) -> bool:
    """Whether the noted copy is of *path*, also after the folders moved to another drive."""
    if os.path.normcase(note["of"]) == os.path.normcase(str(path)):
        return True
    folder_and_name = [part.lower() for part in re.split(r"[\\/]", note["of"])[-2:]]
    return folder_and_name == [path.parent.name.lower(), path.name.lower()]


def _older_copy_is_of(copy: Path, path: Path, config: Config) -> bool:
    """Whether a copy with no note is of *path*. ``ledblinky fix`` keeps its copies of a
    HyperSpin menu's Settings.ini among those of LEDBlinky's own file of that name."""
    if path.name.lower() != "settings.ini":
        return True
    try:
        own = re.search(rb"^\s*\[(?:FEOptions|GameOptions)\]", copy.read_bytes(), re.M | re.I) is not None
    except OSError:
        return False
    return own if path.parent == Path(config.ledblinky_dir) else not own and copy.parent == path.parent


def undo_entries(config: Config) -> "list[UndoEntry]":
    """Every automatic copy of LEDBlinky's files, newest first. Read-only."""
    from .backup import sidecar_pattern

    backup_dir = _config_backup_dir(config)
    notes: "dict[Path, dict[str, dict[str, str]]]" = {}
    found: "dict[str, UndoEntry]" = {}
    first: "dict[tuple[str, Path], tuple[datetime, int]]" = {}
    for path in _files_with_copies(config):
        pattern = sidecar_pattern(path)
        for folder in dict.fromkeys([path.parent] + ([backup_dir / "LEDBlinky"] if backup_dir else [])):
            if not folder.is_dir():
                continue
            if folder not in notes:
                notes[folder] = _read_copies_record(folder)
            for copy in folder.iterdir():
                match = pattern.fullmatch(copy.name)
                if match is None:
                    continue
                note = notes[folder].get(copy.name)
                if not (_is_of(note, path) if note else _older_copy_is_of(copy, path, config)):
                    continue
                try:
                    when = datetime.strptime(match.group(1), "%Y%m%d_%H%M%S")
                except ValueError:
                    continue
                key = note["change"] if note else copy.name
                entry = found.setdefault(key, UndoEntry(key, when, note["before"] if note else ""))
                entry.when = min(entry.when, when)
                # A change of several steps can copy a file more than once: the first
                # copy is the file as it was before all of them.
                made = (when, int(match.group(2) or 1))
                if made < first.get((key, path), (datetime.max, 0)):
                    first[key, path] = made
                    entry.files = [pair for pair in entry.files if pair[0] != path] + [(path, copy)]
    from ._utils import numbered_path_key
    return sorted(found.values(), key=lambda e: (e.when, numbered_path_key(Path(e.id))), reverse=True)


@dataclass
class UndoResult:
    """Outcome of :func:`put_back`."""

    entry: UndoEntry
    dry_run: bool
    changed: "list[Path]" = field(default_factory=list)
    same: "list[Path]" = field(default_factory=list)     # already as in the copy
    backups: "list[Path]" = field(default_factory=list)


def put_back(config: Config, copy_id: str, dry_run: bool = True) -> UndoResult:
    """Put the files of one :func:`undo_entries` entry back, all or none.

    *copy_id* is the entry's ``id``, or ``latest``. The files as they are now
    are copied first, so this can be undone too.

    Raises ValueError for an unknown id, OSError when a file can't be read or
    written."""
    entries = undo_entries(config)
    entry = next((e for e in entries if copy_id in (e.id, "latest")), None)
    if entry is None:
        raise ValueError(f"There is no copy {copy_id!r}." if entries
                         else "There are no automatic copies yet: the first change makes one.")
    result = UndoResult(entry, dry_run)
    todo: "list[tuple[Path, bytes, Optional[bytes]]]" = []
    for path, copy in entry.files:
        data = copy.read_bytes()
        now = path.read_bytes() if path.exists() else None
        if data == now:
            result.same.append(path)
        else:
            result.changed.append(path)
            todo.append((path, data, now))
    if dry_run or not todo:
        return result
    with one_change(f"Put back the copy of {entry.time}"):
        result.backups = [b for b in (_backup(path, _config_backup_dir(config)) for path, _d, _n in todo) if b]
    done: "list[tuple[Path, Optional[bytes]]]" = []
    try:
        for path, data, now in todo:
            atomic_write_bytes(path, data)
            done.append((path, now))
    except OSError:
        for path, now in done:
            if now is None:
                path.unlink()
            else:
                atomic_write_bytes(path, now)
        raise
    return result


@dataclass
class GenerateResult:
    controls_path: Optional[Path] = None
    colors_path: Optional[Path] = None
    controls_existing_kept: int = 0
    colors_existing_kept: int = 0
    controls_synthesized: int = 0
    colors_synthesized: int = 0
    #: ROMs still missing an entry afterward: not in SpinDoctor's library and
    #: no ``-listxml`` input data.
    skipped_no_input: int = 0
    warnings: list[str] = field(default_factory=list)
    #: Entries copied back from SpinDoctor's LEDBlinky library.
    controls_from_library: int = 0
    colors_from_library: int = 0
    #: Names of the ROMs that got a new entry in either file.
    added: list[str] = field(default_factory=list)
    #: Names of the ROMs counted in ``skipped_no_input``.
    no_data: list[str] = field(default_factory=list)
    #: Existing entries an overwrite gives other values (counted as synthesized too).
    controls_replaced: int = 0
    colors_replaced: int = 0
    backups: list[Path] = field(default_factory=list)


@one_change("Add missing games")
def generate_for_roms(
    config: Config,
    rom_names: Iterable[str],
    output_dir: Optional[Path] = None,
    overwrite_existing: bool = False,
    dry_run: bool = False,
    library: "Optional[Library]" = None,
    listxml: Optional[dict] = None,
) -> GenerateResult:
    """Add controls.ini and colors.ini entries for the given ROMs that have none.

    Each file is handled on its own: a ROM with a controls.ini entry but no
    Colors.ini entry gets just the Colors.ini one. A missing entry comes from
    SpinDoctor's LEDBlinky library when it holds one (exactly as it was
    pruned), else is synthesized from ``mame -listxml``. Names match
    case-insensitively. New sections are inserted in name order, and every
    existing entry is left exactly as it was, unless ``overwrite_existing``
    is True: then entries for ROMs with ``-listxml`` input data are
    re-synthesized in place (the library is only a fallback).

    A file with nothing to add isn't written. When ``output_dir`` is given,
    both files are written there (the existing entries plus the new ones)
    instead of into ``<ledblinky_dir>``. *library* defaults to
    :class:`~spindoctor.ledblinky_library.Library` at its usual place, and
    *listxml* to MAME's data (pass it when the caller has loaded it already).
    """
    from . import ledblinky_library as _library

    seen: set[str] = set()
    rom_list = []
    for rom in rom_names:
        if rom and rom.lower() not in seen:
            seen.add(rom.lower())
            rom_list.append(rom)
    result = GenerateResult()

    base = output_dir or (Path(config.ledblinky_dir) if config.ledblinky_dir else None)
    if base is None:
        raise ValueError(
            "ledblinky_dir not configured. "
            "Run: spindoctor config set ledblinky_dir <path>  or pass --output-dir."
        )

    src_base = Path(config.ledblinky_dir) if config.ledblinky_dir else None
    src_controls = ledblinky_file(src_base, CONTROLS_INI_NAME) if src_base else None
    src_colors = ledblinky_file(src_base, COLORS_INI_NAME) if src_base else None

    live_controls = _library.RawIni.load(src_controls)
    live_colors = _library.RawIni.load(src_colors)
    lib = library if library is not None else _library.Library()

    # Load Color-RGB.ini so generate writes native P1_BUTTON1=Red format that
    # LedBlinky can actually read.  Fall back to legacy hex format with a warning
    # when Color-RGB.ini is absent so generate still works on a fresh install.
    named_palette = None
    if src_base is not None:
        color_rgb_path = src_base / COLOR_RGB_NAME
        if color_rgb_path.exists():
            try:
                _, named_palette = parse_color_rgb_ini(color_rgb_path)
            except Exception as exc:
                result.warnings.append(
                    f"Could not load {COLOR_RGB_NAME}: {exc} — "
                    f"colors.ini will use legacy ledcolor= format instead of P1_BUTTON1= named format. "
                    f"Run 'ledblinky colors normalize --apply' after generating."
                )
        else:
            result.warnings.append(
                f"{COLOR_RGB_NAME} not found at {color_rgb_path} — "
                f"colors.ini will use legacy ledcolor= format instead of P1_BUTTON1= named format. "
                f"Run 'ledblinky colors normalize --apply' after generating."
            )

    if listxml is None:
        listxml = load_listxml_all(config, warnings=result.warnings)

    def synth_controls(rom: str, info: ControlInfo, nl: str) -> str:
        return _library.render_section(rom, synth_controls_section(info).lines, nl)

    name_color = _color_namer(named_palette) if named_palette is not None else None

    def synth_colors(rom: str, info: ControlInfo, nl: str) -> str:
        section = synth_colors_section(info, config.ledblinky_default_colors,
                                       named_palette=named_palette, name_color=name_color)
        return _library.render_section(rom, section.lines, nl)

    # (kind, live file, library file, synthesizer)
    files = (
        ("controls", live_controls, lib.controls, synth_controls),
        ("colors", live_colors, lib.colors, synth_colors),
    )
    adds: dict[str, dict[str, str]] = {"controls": {}, "colors": {}}
    swaps: dict[str, dict[str, str]] = {"controls": {}, "colors": {}}
    counts = {key: 0 for key in ("controls_kept", "colors_kept", "controls_synth", "colors_synth",
                                 "controls_lib", "colors_lib")}
    added: set[str] = set()
    for rom in rom_list:
        low = rom.lower()
        info = listxml.get(rom) or listxml.get(low)
        can_synth = info is not None and info.has_input
        missing = False
        for kind, live, stored, synth in files:
            if low in live:
                if overwrite_existing and can_synth:
                    swaps[kind][low] = synth(rom, info, live.newline)
                    counts[kind + "_synth"] += 1
                else:
                    counts[kind + "_kept"] += 1
            elif low in stored and not (overwrite_existing and can_synth):
                adds[kind][low] = stored.entries()[low]
                counts[kind + "_lib"] += 1
                added.add(low)
            elif can_synth:
                adds[kind][low] = synth(rom, info, live.newline)
                counts[kind + "_synth"] += 1
                added.add(low)
            else:
                missing = True
        if missing:
            result.skipped_no_input += 1
            result.no_data.append(rom)
    result.controls_existing_kept = counts["controls_kept"]
    result.colors_existing_kept = counts["colors_kept"]
    result.controls_synthesized = counts["controls_synth"]
    result.colors_synthesized = counts["colors_synth"]
    result.controls_from_library = counts["controls_lib"]
    result.colors_from_library = counts["colors_lib"]
    result.added = [rom for rom in rom_list if rom.lower() in added]

    def values(section: str) -> list[str]:
        return [ln.strip() for ln in section.splitlines()[1:] if ln.strip()]

    result.controls_replaced, result.colors_replaced = (
        sum(values(new) != values(live.entries()[low]) for low, new in swaps[kind].items())
        for kind, live, _stored, _synth in files)

    result.controls_path = ledblinky_file(base, CONTROLS_INI_NAME)
    result.colors_path = ledblinky_file(base, COLORS_INI_NAME)
    if dry_run:
        return result

    header = [
        "; Generated/merged by SpinDoctor.",
        f"; {datetime.now().isoformat(timespec='seconds')}",
        "; Existing community-maintained entries are preserved as-is.",
    ]
    for kind, live, _stored, _synth in files:
        path = result.controls_path if kind == "controls" else result.colors_path
        if not (adds[kind] or swaps[kind]) and output_dir is None:
            continue   # nothing missing: leave the file alone
        if not live.sections and not live.preamble.strip():
            live = _library.RawIni(live.newline.join(header + ["", ""]))
        text = live.render(add=adds[kind], replace=swaps[kind])
        if output_dir is None and config.backup_before_modify:
            b = _backup(path, _config_backup_dir(config))
            if b:
                result.backups.append(b)
        _library.write_raw(path, text)
    return result


# ─── audit ────────────────────────────────────────────────────────────────────


@dataclass
class CoverageRow:
    rom_name: str
    in_listxml: bool = False
    has_input: bool = False
    in_controls_ini: bool = False
    in_colors_ini: bool = False
    #: SpinDoctor's LEDBlinky library holds an entry the live files lack.
    in_library: bool = False
    #: Wheels listing the game (empty for a parent or a ROM-folder audit).
    wheels: list[str] = field(default_factory=list)
    #: For a parent ROM that's in no wheel: one of its clones that is.
    parent_of: str = ""

    @property
    def status(self) -> str:
        if self.in_controls_ini and self.in_colors_ini:
            return "covered"
        if self.in_library:
            return "from-library"
        if self.has_input:
            return "would-synth"
        if self.in_listxml:
            return "no-input"
        return "missing"


def inspect_rom(config: Config, rom_name: str) -> dict:
    """Collect all LEDBlinky-relevant data for one ROM for diagnostic purposes.

    Returns a dict with keys:

    ``rom_name``        — the name looked up
    ``colors_ini_path`` — Path to Colors.ini (may not exist)
    ``colors_entry``    — list of ``"key=value"`` strings from Colors.ini, or ``[]``
    ``controls_ini_path`` — Path to controls.ini
    ``controls_entry``  — list of ``"key=value"`` strings from controls.ini, or ``[]``
    ``xml_path``        — Path to LEDBlinkyControls.xml
    ``xml_emulators``   — list of emulator names found in the XML
    ``xml_rom_entries`` — list of ``{"emulator": ..., "attrs": {...}}`` for each
                          ``<controlGroup>`` of the game (and any other element with
                          its name), with ``"colors"``: control name -> color
    ``ini_read``        — whether LEDBlinky reads the two INI files for the game:
                          not when all its groups are on wheels without MAME in the name
    ``log_path``        — path to LEDBlinky's log (``LEDBlinky.log`` on current
                          installs), or a guessed path if none is present
    ``listxml``         — ``{"players": N, "buttons": N, "controls": [...]}`` or ``None``
    ``warnings``        — list of diagnostic warning strings
    """
    result: dict = {
        "rom_name": rom_name,
        "colors_ini_path": None,
        "colors_entry": [],
        "controls_ini_path": None,
        "controls_entry": [],
        "xml_path": None,
        "xml_emulators": [],
        "xml_rom_entries": [],
        "ini_read": True,
        "log_path": None,
        "listxml": None,
        "warnings": [],
    }

    if not config.ledblinky_dir:
        result["warnings"].append("ledblinky_dir is not configured.")
        return result

    base = Path(config.ledblinky_dir)

    # Colors.ini
    colors_path = ledblinky_file(base, COLORS_INI_NAME)
    result["colors_ini_path"] = colors_path
    if colors_path.exists():
        sections = parse_existing_colors_ini(colors_path)
        entry = sections.get(rom_name)
        if entry is None:
            # Try case-insensitive search
            lower = rom_name.lower()
            for k, v in sections.items():
                if k.lower() == lower:
                    entry = v
                    result["warnings"].append(
                        f"Colors.ini: found [{k}] (case differs from [{rom_name}]). "
                        f"LEDBlinky lookup is case-sensitive on some versions."
                    )
                    break
        result["colors_entry"] = entry.lines if entry else []
        if not entry:
            result["warnings"].append(
                f"Colors.ini: no section [{rom_name}] found — "
                f"LEDBlinky will use its DEFAULT control group colors."
            )
    else:
        result["warnings"].append(f"Colors.ini not found at {colors_path}.")

    # controls.ini
    controls_path = ledblinky_file(base, CONTROLS_INI_NAME)
    result["controls_ini_path"] = controls_path
    if controls_path.exists():
        sections = parse_existing_controls_ini(controls_path)
        entry = sections.get(rom_name)
        if entry is None:
            lower = rom_name.lower()
            for k, v in sections.items():
                if k.lower() == lower:
                    entry = v
                    result["warnings"].append(
                        f"controls.ini: found [{k}] (case differs from [{rom_name}])."
                    )
                    break
        result["controls_entry"] = entry.lines if entry else []
        if not entry:
            result["warnings"].append(
                f"controls.ini: no section [{rom_name}] found — "
                f"LEDBlinky may not know which buttons this game uses."
            )
    else:
        result["warnings"].append(f"controls.ini not found at {controls_path}.")

    # LEDBlinkyControls.xml — scan for the ROM name and emulator structure
    xml_path = base / CONTROLS_XML_NAME
    result["xml_path"] = xml_path
    if xml_path.exists():
        try:
            import xml.etree.ElementTree as _ET
            tree = _ET.parse(xml_path)
            root = tree.getroot()
            # Collect emulator names
            emulators = [(el.get("emuname") or el.get("name"), el) for el in root.iter("emulator")
                         if el.get("emuname") or el.get("name")]
            result["xml_emulators"] = [name for name, _el in emulators]
            # The game's control group in any emulator section
            wanted = (game_group_name(rom_name).lower(), rom_name.lower())
            xml_entries = []
            for name, emu in emulators:
                for el in emu.iter():
                    n = el.get("groupName") or el.get("name") or el.get("romName") or ""
                    if el is not emu and n.lower() in wanted:
                        xml_entries.append({
                            "tag": el.tag,
                            "emulator": name,
                            "attrs": dict(el.attrib),
                            "colors": {c.get("name", ""): c.get("color", "") for c in el.iter("control")
                                       if c.get("color")},
                        })
            result["xml_rom_entries"] = xml_entries
            result["ini_read"] = not xml_entries or any(is_mame_named(e["emulator"]) for e in xml_entries)
            if not xml_entries:
                result["warnings"].append(
                    f"LEDBlinkyControls.xml: no entry for [{rom_name}] found. "
                    f"LEDBlinky will use the DEFAULT control group for the emulator. "
                    f"Colors.ini overrides may or may not apply depending on LEDBlinky version."
                )
        except Exception as exc:
            result["warnings"].append(f"LEDBlinkyControls.xml could not be parsed: {exc}")
    else:
        result["warnings"].append(f"LEDBlinkyControls.xml not found at {xml_path}.")

    # LEDBlinky log file. The real filename on current LEDBlinky installs is
    # "LEDBlinky.log" (confirmed on a live cabinet); the older ".txt" variants
    # are checked too for compatibility. Getting this right matters — the log is
    # where LEDBlinky records the exact system+rom RocketLauncher sends at launch
    # (and "Event Dropped" lines when it can't reach its primary instance).
    for log_name in ("LEDBlinky.log", "LedBlinky.log",
                     "LEDBlinkyLog.txt", "LedBlinkyLog.txt", "log.txt"):
        lp = base / log_name
        if lp.exists():
            result["log_path"] = lp
            break
    if result["log_path"] is None:
        result["log_path"] = base / "LEDBlinky.log"  # guessed path
        result["warnings"].append(
            f"LEDBlinky log not found at expected path ({result['log_path']}). "
            f"Enable logging in LEDBlinky's Settings to capture game-launch events."
        )

    # MAME listxml
    listxml = load_listxml_all(config, warnings=result["warnings"])
    info = listxml.get(rom_name) or listxml.get(rom_name.lower())
    if info:
        result["listxml"] = {
            "description": info.description,
            "players": info.num_players,
            "buttons": info.num_buttons,
            "controls": info.control_types,
            "has_input": info.has_input,
        }
    else:
        result["warnings"].append(
            f"MAME listxml: no entry for [{rom_name}] — "
            f"either MAME is not configured, or this ROM is not in MAME's database."
        )

    if not result["ini_read"]:
        # What the two files and MAME lack says nothing about this game.
        result["warnings"] = [w for w in result["warnings"]
                              if not w.startswith(("Colors.ini: no section", "controls.ini: no section",
                                                   "MAME listxml: no entry"))]
    return result


def audit_coverage(
    config: Config,
    rom_names: Iterable[str],
    *,
    library: "Optional[Library]" = None,
    listxml: Optional[dict] = None,
    scope: "Optional[WheelScope]" = None,
    live: "Optional[tuple[RawIni, RawIni]]" = None,
) -> list[CoverageRow]:
    """Return per-ROM coverage info: existing entries vs. library / -listxml.

    Names match case-insensitively, as ``generate`` adds them. *library*
    defaults to SpinDoctor's LEDBlinky library; *listxml* to MAME's data
    (which runs ``mame -listxml`` if it isn't cached; ``doctor`` passes the
    cached data or ``{}``). With *scope* each row names the wheels listing it.
    """
    from . import ledblinky_library as _library

    live_controls, live_colors = live if live is not None else _library.load_live_inis(config)
    lib = library if library is not None else _library.Library()
    if listxml is None:
        listxml = load_listxml_all(config)

    rows: list[CoverageRow] = []
    for rom in rom_names:
        low = rom.lower()
        info = listxml.get(rom) or listxml.get(low)
        in_controls = low in live_controls
        in_colors = low in live_colors
        rows.append(CoverageRow(
            rom_name=rom,
            in_listxml=info is not None,
            has_input=bool(info and info.has_input),
            in_controls_ini=in_controls,
            in_colors_ini=in_colors,
            in_library=((not in_controls and low in lib.controls)
                        or (not in_colors and low in lib.colors)),
            wheels=list(scope.wheels_of.get(low, [])) if scope else [],
            parent_of=scope.parent_of.get(low, "") if scope else "",
        ))
    return rows


# ─── helpers ──────────────────────────────────────────────────────────────────


_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe(name: str) -> str:
    return _SAFE_RE.sub("_", name)[:120] or "_"

# ═══════════════════════════════════════════════════════════════════════════
# HyperSpin Search special-menu compatibility (scan / apply_fix)
# ═══════════════════════════════════════════════════════════════════════════


# Special menus whose Settings.ini can carry LedBlinky process hooks. Search
# is the default; Genre / Favorites are checked via --menus (doctor: all three).
SEARCH_MENU_NAMES = ["Search", "Genre", "Favorites"]

LEDBLINKY_HOOK_KEYS = ["Start_Hyperspin_Process", "Exit_Hyperspin_Process"]
LEDBLINKY_HOOK_MARKER = "LEDBlinky"   # the binary referenced in the hook value
LEDBLINKY_DISABLE_TAG = "; disabled by spindoctor ledblinky fix"

# ── LedBlinky filename constants ──────────────────────────────────────────────
# All LedBlinky filenames are defined here as constants so there is a single
# source of truth for their exact casing.  LedBlinky is a Windows application
# and uses mixed-case names; Linux filesystems are case-sensitive, so even a
# single character difference (e.g. "colors.ini" vs "Colors.ini") silently
# breaks path lookups on CI and in real Linux deployments.
#
# Rule: never write a LedBlinky filename as a bare string literal anywhere in
# this module.  Always reference the constant.
CONTROLS_XML_NAME = "LEDBlinkyControls.xml"   # XML control database
CONTROLS_INI_NAME = "controls.ini"            # per-ROM button layout (lowercase — LedBlinky's own casing)
COLORS_INI_NAME   = "Colors.ini"              # per-ROM named colors  (capital C — LedBlinky's own casing)
# COLOR_RGB_NAME is defined further down, near its related functions.


def ledblinky_file(folder, name: str) -> Path:
    """*folder*'s file *name* as it is really spelled there (a cabinet's
    ``Controls.ini``), else *folder* / *name*. Writing through it keeps the
    cabinet's file name: Windows would otherwise rename ``Controls.ini`` to
    ``controls.ini`` on replace, and a case-sensitive disk would get a second
    file."""
    folder = Path(folder)
    low = name.lower()
    try:
        with os.scandir(folder) as entries:
            found = [e.name for e in entries if e.name.lower() == low and e.is_file()]
    except OSError:
        found = []
    if name in found or not found:
        return folder / name
    return folder / sorted(found)[0]


# ─── path helpers ─────────────────────────────────────────────────────────────

def _controls_xml_path(config: Config) -> Optional[Path]:
    if not config.ledblinky_dir:
        return None
    return Path(config.ledblinky_dir) / CONTROLS_XML_NAME


def _menu_ini_path(config: Config, menu_name: str) -> Optional[Path]:
    """Locate a HyperSpin special-menu Settings.ini.

    HyperSpin stores these under ``<hyperspin_dir>/Menu/<MenuName>/Settings.ini``.
    Returns ``None`` if ``hyperspin_dir`` is unset.
    """
    if not config.hyperspin_dir:
        return None
    return Path(config.hyperspin_dir) / "Menu" / menu_name / "Settings.ini"


def _hs_settings_ini(config: Config) -> Optional[Path]:
    if not config.hyperspin_dir:
        return None
    return Path(config.hyperspin_dir) / "Settings" / "Settings.ini"


def wheel_section_name(system: str) -> str:
    """The ``<emulator emuname>`` LedBlinky looks wheel *system* up by.

    Spaces become ``_``, and the name is cut at its last dot, as if that
    were a file extension: ``Nokia N-Gage 2.0`` -> ``Nokia_N-Gage_2``,
    ``Tiger Game.com`` -> ``Tiger_Game`` (``UnknownGames.dat`` lists games
    under the cut name).  Game names keep their dots.  LedBlinky upper-cases
    both sides, so case doesn't matter.
    """
    name = system.strip()
    if "." in name:
        name = name.rsplit(".", 1)[0]
    return name.replace(" ", "_")


def unreachable_sections(config: Config) -> "list[dict[str, str]]":
    """``<emulator>`` sections with a dot in their name that no wheel reaches.

    A wheel's name is cut at its last dot before LedBlinky looks it up, so a
    section named after the whole name (``Tiger_Game.com``) is never used:
    the wheel's games light nothing of their own.  A dotted section is
    reached only by a wheel with a second dot (``A.B.C`` -> ``A.B``).  Each
    entry: ``emuname``, the Main Menu ``wheel`` it was named after ("" if
    none) and the name LedBlinky asks for instead (``use``).  Read-only.
    """
    xml = _controls_xml_path(config)
    if xml is None or not xml.is_file():
        return []
    names = re.findall(r'<emulator\b[^>]*\bemuname="([^"]*)"', _read_editable_text(xml))
    dotted = [n for n in names if "." in n]
    if not dotted:
        return []
    wheels: list[str] = []
    menu = config.databases_dir / "Main Menu" / "Main Menu.xml" if config.hyperspin_dir else None
    if menu is not None and menu.is_file():
        wheels = re.findall(r'<game\b[^>]*\bname="([^"]*)"', _read_editable_text(menu))
    reached = {wheel_section_name(w).upper() for w in wheels}
    by_full = {w.strip().replace(" ", "_").upper(): w for w in wheels}
    out = []
    for name in dotted:
        if name.upper() in reached:
            continue
        wheel = by_full.get(name.upper(), "")
        out.append({"emuname": name, "wheel": wheel,
                    "use": wheel_section_name(wheel) if wheel else ""})
    return out


# ─── INI scanning / patching ──────────────────────────────────────────────────

_HOOK_LINE_RE = re.compile(
    r"^\s*(" + "|".join(re.escape(k) for k in LEDBLINKY_HOOK_KEYS) + r")\s*=",
    re.IGNORECASE,
)


def _ini_has_ledblinky_hook(path: Path) -> bool:
    if not path.exists():
        return False
    try:
        text = _read_editable_text(path)
    except OSError:
        return False
    for line in text.splitlines():
        if not _HOOK_LINE_RE.match(line):
            continue
        if LEDBLINKY_HOOK_MARKER.lower() in line.lower():
            return True
    return False


def _comment_out_hooks(text: str) -> tuple[str, int]:
    """Comment out any active LedBlinky hook lines.

    Returns ``(new_text, lines_changed)``. Lines that are already commented
    (``;`` or ``#`` prefix) are left alone.
    """
    out_lines: list[str] = []
    changed = 0
    for line in text.splitlines(keepends=True):
        stripped = line.lstrip()
        if stripped.startswith(";") or stripped.startswith("#"):
            out_lines.append(line)
            continue
        if not _HOOK_LINE_RE.match(line):
            out_lines.append(line)
            continue
        if LEDBLINKY_HOOK_MARKER.lower() not in line.lower():
            out_lines.append(line)
            continue
        body = line.rstrip("\r\n")
        ending = line[len(body):]
        out_lines.append(f";{body}  {LEDBLINKY_DISABLE_TAG}{ending}")
        changed += 1
    return "".join(out_lines), changed


# ─── public API ───────────────────────────────────────────────────────────────

def scan(config: Config, menus: Optional[list[str]] = None) -> dict:
    """Audit the current setup for LedBlinky hooks in HyperSpin's special menus.

    Read-only. Always safe to run. ``LEDBlinkyControls.xml`` is not checked
    for these menus (LedBlinky never looks them up in it), only for
    ``<emulator>`` sections no wheel can reach (:func:`unreachable_sections`).
    """
    menus = menus or [SEARCH_MENU_NAMES[0]]   # default: Search

    controls_xml = _controls_xml_path(config)
    controls_xml_exists = controls_xml is not None and controls_xml.exists()

    menu_inis: list[dict] = []
    for menu in menus:
        p = _menu_ini_path(config, menu)
        if p is None:
            continue
        menu_inis.append({
            "menu": menu,
            "path": p,
            "exists": p.exists(),
            "has_hooks": _ini_has_ledblinky_hook(p),
        })

    # Also surface hooks in the global Settings.ini — informational only,
    # SpinDoctor does NOT touch this one (LedBlinky needs it to function).
    global_ini = _hs_settings_ini(config)
    global_has_hooks = _ini_has_ledblinky_hook(global_ini) if global_ini else False

    issues: list[str] = []
    if not config.ledblinky_dir:
        issues.append(
            "ledblinky_dir is not set. Run: "
            "spindoctor config set ledblinky_dir <path-to-LEDBlinky-folder>"
        )
    elif controls_xml is not None and not controls_xml_exists:
        issues.append(
            f"LEDBlinkyControls.xml not found at {controls_xml}. "
            "LedBlinky may not be installed at the configured ledblinky_dir."
        )

    for info in menu_inis:
        if info["has_hooks"]:
            issues.append(
                f"{info['menu']} menu Settings.ini contains a LedBlinky process hook "
                f"({info['path']}). It starts or stops LEDBlinky.exe when the menu opens or closes."
            )

    # A wheel name is cut at its last dot before LedBlinky matches it.
    unreachable = unreachable_sections(config) if controls_xml_exists else []
    for sec in unreachable:
        if sec["wheel"]:
            issues.append(
                f"LEDBlinkyControls.xml section '{sec['emuname']}' is never used: LedBlinky cuts the "
                f"wheel name '{sec['wheel']}' at its last dot and looks it up as '{sec['use']}'. "
                f"Rename the section emuname=\"{sec['use']}\" (`ledblinky profiles --apply` does)."
            )
        else:
            issues.append(
                f"LEDBlinkyControls.xml section '{sec['emuname']}' has a dot in its name, so no wheel "
                "reaches it: LedBlinky cuts wheel names at their last dot before matching."
            )

    return {
        "ledblinky_dir_set": bool(config.ledblinky_dir),
        "ledblinky_dir_exists": bool(config.ledblinky_dir) and Path(config.ledblinky_dir).exists(),
        "controls_xml_path": controls_xml,
        "controls_xml_exists": controls_xml_exists,
        "menu_inis": menu_inis,
        "global_settings_ini": global_ini,
        "global_settings_has_hooks": global_has_hooks,
        "unreachable_sections": unreachable,
        "issues": issues,
        "ok": not issues,
    }


def apply_fix(
    config: Config,
    output_base: Optional[Path] = None,
    dry_run: bool = False,
    backup: bool = True,
    menus: Optional[list[str]] = None,
) -> dict:
    """Comment out LedBlinky process hooks in per-menu Settings.ini files.

    ``LEDBlinkyControls.xml`` is left alone: LedBlinky never looks these
    menus up in it, so an entry for them would change nothing.

    - When ``output_base`` is set, mirror the source folder structure under
      it instead of writing in-place. Backups are skipped in this mode.
    - When ``dry_run`` is set, return the same shape but write nothing.
    - When ``backup`` is True (default) and writing in-place, save a
      timestamped ``.YYYYMMDD_HHMMSS.bak`` for each modified file (under
      ``config.backup_dir/LEDBlinky/`` when set, else next to the file).
    """
    menus = menus or [SEARCH_MENU_NAMES[0]]

    results: dict = {
        "dry_run": dry_run,
        "backup": backup and output_base is None,
        "menus": menus,
        "menu_inis": [],             # [{"menu":..., "path": Path, "lines_changed": int, "wrote": bool}]
        "errors": [],
    }

    # ── HyperSpin per-menu Settings.ini ───────────────────────────────────────
    for menu in menus:
        src_ini = _menu_ini_path(config, menu)
        if src_ini is None:
            results["errors"].append(
                f"hyperspin_dir is not set; skipping {menu} menu INI patch."
            )
            continue

        if output_base is not None:
            dst_ini = output_base / "Menu" / menu / "Settings.ini"
        else:
            dst_ini = src_ini

        info: dict = {
            "menu": menu,
            "path": dst_ini,
            "src": src_ini,
            "lines_changed": 0,
            "wrote": False,
        }

        if not src_ini.exists():
            info["error"] = f"not found: {src_ini}"
            results["menu_inis"].append(info)
            continue

        try:
            text = _read_editable_text(src_ini)
        except OSError as e:
            results["errors"].append(f"{menu} INI: {e}")
            results["menu_inis"].append(info)
            continue

        new_text, changed = _comment_out_hooks(text)
        info["lines_changed"] = changed

        if changed and not dry_run:
            try:
                if backup and output_base is None:
                    _backup(src_ini, _config_backup_dir(config), before=f"{menu} menu fix")
                dst_ini.parent.mkdir(parents=True, exist_ok=True)
                _write_windows_text(dst_ini, new_text, source=src_ini)
                info["wrote"] = True
            except OSError as e:
                results["errors"].append(f"{menu} INI: {e}")

        results["menu_inis"].append(info)

    return results


# ─── Settings.ini patch ────────────────────────────────────────────────────────


def list_lwa_files(config: Config) -> list[str]:
    """Return a sorted list of ``.lwa`` / ``.lwax`` paths relative to the ``lwa`` subdirectory.

    LedBlinky stores animation files in ``<ledblinky_dir>/lwa/`` and its
    subdirectories.  Both the classic ``.lwa`` and the newer ``.lwax`` (extended)
    formats are included.  The returned paths are relative to ``lwa/``
    (e.g. ``Slow Fade.lwax`` or ``subdir\\pattern.lwax``) because LedBlinky
    always prepends the ``lwa\\`` prefix itself when resolving ``FELWAFile``
    and ``GamePlayLWAFile`` in ``Settings.ini``.  Returning the full
    ``lwa\\Slow Fade.lwax`` path would produce a double ``lwa\\lwa\\`` prefix.

    Returns an empty list if ``ledblinky_dir`` is not set or the ``lwa``
    subdirectory does not exist yet.
    """
    if not config.ledblinky_dir:
        return []
    lwa_dir = Path(config.ledblinky_dir) / "lwa"
    if not lwa_dir.is_dir():
        return []
    matches = [
        p
        for p in lwa_dir.rglob("*")
        if p.is_file() and p.suffix.lower() in (".lwa", ".lwax")
    ]
    return sorted(str(p.relative_to(lwa_dir)) for p in matches)


def _patch_ini_keys(
    text: str, patches: "dict[str, dict[str, str]]"
) -> "tuple[str, list[str], list[str]]":
    """Patch ``key=value`` pairs in specific sections of an INI text blob.

    ``patches`` maps ``{section_name: {key: new_value}}``.  Only lines whose
    key matches exactly (case-sensitive) are touched; everything else —
    comments, blank lines, ordering, line endings — is preserved verbatim.

    Returns ``(patched_text, list_of_human_readable_change_descriptions,
    keys_the_text_does_not_have)``.
    """
    lines = text.splitlines(keepends=True)
    current_section: Optional[str] = None
    result: list[str] = []
    changes: list[str] = []
    missing = {key for section in patches.values() for key in section}

    for line in lines:
        stripped = line.strip()
        # Track current [Section]
        if stripped.startswith("[") and stripped.endswith("]"):
            current_section = stripped[1:-1]
            result.append(line)
            continue

        if current_section and current_section in patches:
            section_patches = patches[current_section]
            replaced = False
            for key, new_value in section_patches.items():
                # Match "Key=..." or "Key =..." (with optional space before =)
                if re.match(rf"^{re.escape(key)}\s*=", stripped):
                    missing.discard(key)
                    old_value = stripped.split("=", 1)[1]
                    if old_value != new_value:
                        ending = (
                            "\r\n" if line.endswith("\r\n")
                            else "\n" if line.endswith("\n")
                            else ""
                        )
                        result.append(f"{key}={new_value}{ending}")
                        changes.append(
                            f"[{current_section}] {key}: "
                            f"'{old_value}' → '{new_value}'"
                        )
                    else:
                        result.append(line)
                    replaced = True
                    break
            if not replaced:
                result.append(line)
        else:
            result.append(line)

    return "".join(result), changes, sorted(missing)


def _animation_on_disk(config: Config, name: str) -> str:
    """*name* as Settings.ini has to spell it; ValueError when it isn't there.

    Blank and LEDBlinky's own ``<...>`` values, such as ``<Random>``, name no file.
    """
    if not name or (name.startswith("<") and name.endswith(">")):
        return name
    for found in list_lwa_files(config):
        if found.replace("\\", "/").lower() == name.replace("\\", "/").lower():
            return found
    raise ValueError(
        f"There is no animation named '{name}' in {Path(config.ledblinky_dir) / 'lwa'}. "
        "Use the name of a file in that folder, with its ending."
    )


@dataclass
class SettingsPatchResult:
    """Outcome of :func:`patch_ledblinky_settings`."""

    settings_path: Optional[Path] = None
    backup_path: Optional[Path] = None
    changes: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)   # settings the file doesn't have
    dry_run: bool = False


def patch_ledblinky_settings(
    config: Config,
    fe_lwa_file: Optional[str] = None,
    ss_lwa_file: Optional[str] = None,
    game_play_lwa_file: Optional[str] = None,
    dry_run: bool = True,
    backup: bool = True,
) -> SettingsPatchResult:
    """Patch ``<ledblinky_dir>/Settings.ini`` for better idle and in-game behavior.

    Parameters
    ----------
    fe_lwa_file:
        Animation file (basename only, e.g. ``"Slow Fade.lwa"``) to set as the
        frontend active animation (``FELWAFile`` in ``[FEOptions]``).
        Pass ``None`` to leave the key unchanged.
        Pass ``""`` to silence all animation (static colors while browsing).
    ss_lwa_file:
        Animation file to set as the screen saver animation
        (``FEScreenSaverLWAFile`` in ``[FEOptions]``).
        Pass ``None`` to leave the key unchanged.
        Pass ``""`` to silence the screen saver animation.
    game_play_lwa_file:
        Animation file for buttons *not* used by the current game during
        gameplay (``GamePlayLWAFile`` in ``[GameOptions]``).
        Pass ``None`` to leave the key unchanged.
        Pass ``""`` to silence the random-flash on unused buttons and let them
        fall back to their ``defaultInactive`` color (typically ``0,0,0,0`` =
        off in the default control group).

    Raises
    ------
    ValueError
        If ``ledblinky_dir`` is not configured, ``Settings.ini`` is absent, or
        an animation file isn't in the ``lwa`` folder.
    """
    result = SettingsPatchResult(dry_run=dry_run)

    if not config.ledblinky_dir:
        raise ValueError(
            "ledblinky_dir not configured. "
            "Run: spindoctor config set ledblinky_dir <path>"
        )

    settings_path = Path(config.ledblinky_dir) / "Settings.ini"
    result.settings_path = settings_path

    if not settings_path.exists():
        raise ValueError(f"Settings.ini not found at {settings_path}")

    text = _read_editable_text(settings_path)

    # Build patch map — only the keys the caller explicitly passed a value for.
    patches: dict[str, dict[str, str]] = {}
    for section, key, value in (
        ("GameOptions", "GamePlayLWAFile", game_play_lwa_file),
        ("FEOptions", "FELWAFile", fe_lwa_file),
        ("FEOptions", "FEScreenSaverLWAFile", ss_lwa_file),
    ):
        if value is not None:
            patches.setdefault(section, {})[key] = _animation_on_disk(config, value)

    new_text, changes, result.missing = _patch_ini_keys(text, patches)
    result.changes = changes

    if changes and not dry_run:
        if backup:
            result.backup_path = _backup(settings_path, _config_backup_dir(config), before="Animations")
        _write_windows_text(settings_path, new_text)

    return result


def read_ledblinky_settings_keys(config: Config) -> "dict[str, str]":
    """Read current values of the patchable animation keys from ``Settings.ini``.

    Returns a dict keyed by INI key name
    (e.g. ``{"FELWAFile": "Slow Fade.lwa", "FEScreenSaverLWAFile": "Slow Fade.lwa"}``).
    Keys absent from the file are absent from the result.
    Returns an empty dict if ``ledblinky_dir`` is not configured or
    ``Settings.ini`` is absent.
    """
    if not config.ledblinky_dir:
        return {}
    settings_path = Path(config.ledblinky_dir) / "Settings.ini"
    if not settings_path.exists():
        return {}

    targets: dict[str, set[str]] = {
        "FEOptions": {"FELWAFile", "FEScreenSaverLWAFile"},
        "GameOptions": {"GamePlayLWAFile"},
    }
    result: dict[str, str] = {}
    current_section: Optional[str] = None

    for line in _read_editable_text(settings_path).splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            current_section = stripped[1:-1]
            continue
        if current_section and current_section in targets:
            for key in targets[current_section]:
                if re.match(rf"^{re.escape(key)}\s*=", stripped):
                    result[key] = stripped.split("=", 1)[1]
                    break

    return result


# ─── Color-RGB.ini management ─────────────────────────────────────────────────

COLOR_RGB_NAME = "Color-RGB.ini"


@dataclass
class ColorEntry:
    """One named color from ``Color-RGB.ini`` (intensity 0-48 per channel)."""

    name: str
    r: int   # 0-48
    g: int   # 0-48
    b: int   # 0-48

    def to_hex(self) -> str:
        """Return ``#RRGGBB`` string (0-48 intensity scaled to 0-255)."""
        return "#{:02X}{:02X}{:02X}".format(
            round(self.r / 48 * 255),
            round(self.g / 48 * 255),
            round(self.b / 48 * 255),
        )

    @classmethod
    def from_hex(cls, name: str, hex_str: str) -> "ColorEntry":
        """Build a :class:`ColorEntry` from a ``RRGGBB`` or ``#RRGGBB`` string.

        The 0-255 channel values are scaled down to the 0-48 intensity range
        used by ``Color-RGB.ini``.
        """
        h = hex_str.lstrip("#")
        if len(h) != 6:
            raise ValueError(
                f"Expected exactly 6 hex digits (RRGGBB), got '{hex_str}'"
            )
        try:
            r255 = int(h[0:2], 16)
            g255 = int(h[2:4], 16)
            b255 = int(h[4:6], 16)
        except ValueError:
            raise ValueError(
                f"'{hex_str}' contains invalid characters. "
                "Expected 6 hex digits (0-9, A-F), e.g. 'FF0000' for red."
            )
        return cls(
            name=name,
            r=round(r255 / 255 * 48),
            g=round(g255 / 255 * 48),
            b=round(b255 / 255 * 48),
        )


def parse_color_rgb_ini(path: Path) -> "tuple[list[str], list[ColorEntry]]":
    """Parse ``Color-RGB.ini`` into header lines and ordered color entries.

    The *header* is every line that appears before ``[Colors]`` (comments,
    blanks, version sections) and is preserved verbatim on write so the file
    round-trips cleanly.
    """
    raw = _read_editable_text(path)
    header: list[str] = []
    entries: list[ColorEntry] = []
    in_colors = False

    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.lower() == "[colors]":
            in_colors = True
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            in_colors = False
        if not in_colors:
            header.append(line)
            continue
        if not stripped or stripped.startswith(";"):
            continue
        if "=" in stripped:
            name_part, _, val = stripped.partition("=")
            parts = [p.strip() for p in val.split(",")]
            if len(parts) == 3:
                try:
                    entries.append(ColorEntry(
                        name=name_part.strip(),
                        r=int(parts[0]),
                        g=int(parts[1]),
                        b=int(parts[2]),
                    ))
                except ValueError:
                    pass  # skip malformed lines silently

    return header, entries


def write_color_rgb_ini(
    header: "list[str]",
    entries: "list[ColorEntry]",
    path: Path,
) -> None:
    """Update palette entries in order, retaining comments and other sections."""
    if path.exists():
        raw = _read_editable_text(path)
        newline = "\r\n" if "\r\n" in raw else "\n"
        out: list[str] = []
        index = 0
        in_colors = False
        saw_colors = False
        pattern = re.compile(
            r"^([ \t]*)([^=]+?)([ \t]*=[ \t]*)(-?\d+)[ \t]*,"
            r"[ \t]*(-?\d+)[ \t]*,[ \t]*(-?\d+)([ \t]*)$"
        )

        def append_remaining() -> None:
            nonlocal index
            if index < len(entries) and out and not out[-1].endswith(("\n", "\r")):
                out.append(newline)
            for entry in entries[index:]:
                out.append(f"{entry.name}={entry.r},{entry.g},{entry.b}{newline}")
            index = len(entries)

        for line in raw.splitlines(keepends=True):
            stripped = line.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                if in_colors:
                    append_remaining()
                in_colors = stripped.lower() == "[colors]"
                saw_colors |= in_colors
                out.append(line)
                continue
            match = pattern.fullmatch(line.rstrip("\r\n")) if in_colors else None
            if match and not stripped.startswith(";"):
                if index < len(entries):
                    entry = entries[index]
                    previous = ColorEntry(match[2].strip(), int(match[4]), int(match[5]), int(match[6]))
                    if entry == previous:
                        out.append(line)
                    else:
                        ending = line[len(line.rstrip("\r\n")):]
                        out.append(f"{match[1]}{entry.name}{match[3]}"
                                   f"{entry.r},{entry.g},{entry.b}{match[7]}{ending}")
                    index += 1
            else:
                out.append(line)
        if not saw_colors:
            if out and not out[-1].endswith(("\n", "\r")):
                out.append(newline)
            out.append(f"[Colors]{newline}")
        append_remaining()
        _write_windows_text(path, "".join(out))
        return

    lines: list[str] = list(header)
    # Drop trailing blank lines from the header — we'll add a fresh one
    while lines and not lines[-1].strip():
        lines.pop()
    lines.append("")
    lines.append("[Colors]")
    for e in entries:
        lines.append(f"{e.name}={e.r},{e.g},{e.b}")
    lines.append("")
    # Write with explicit newline="" so Python's text-mode translation does not
    # double the \r on Windows (open() newline="" has been supported since
    # Python 3.0; write_text(newline=) only exists from Python 3.10+).
    _write_windows_text(path, "\r\n".join(lines))


def _replace_color_in_colors_ini(
    path: Path, old_name: str, new_name: str
) -> "tuple[str, int]":
    """Replace exact color-name values in ``Colors.ini``.

    Only touches lines where the entire value (right-hand side of ``=``) is
    exactly ``old_name``.  Hex-value entries such as ``ledcolor1=FF0000`` are
    not affected.

    Returns ``(new_text, replacement_count)``.  Does **not** write to disk.
    """
    if not path.exists():
        return "", 0
    text = _read_editable_text(path)
    # ^(?!;)([^=]+=)  — non-comment line with a key=
    # \s*<OldName>\s*\r?$  — value is exactly old_name (with optional blanks)
    pattern = re.compile(
        rf"^(?![ \t]*;)([^=\r\n]+=)[ \t]*{re.escape(old_name)}[ \t]*(?=\r?$)",
        re.MULTILINE,
    )
    # Callable replacement: a color name may legitimately contain characters
    # that a template replacement would misread as backreferences/escapes
    # (e.g. a name copied from a path). See the Windows-7 regex note in
    # docs/cabinet-architecture-reference.md.
    new_text, count = pattern.subn(lambda m: f"{m.group(1)}{new_name}", text)
    return new_text, count


def _replace_color_in_controls_xml(
    path: Path, old_name: str, new_name: str
) -> "tuple[str, int]":
    """Replace ``color="<old_name>"`` XML attributes in ``LEDBlinkyControls.xml``.

    Returns ``(new_text, replacement_count)``.  Does **not** write to disk.
    """
    if not path.exists():
        return "", 0
    count = 0

    def _one(m):
        nonlocal count
        if _xml_unescape(m.group(1)) != old_name:
            return m.group(0)
        count += 1
        return f'color="{_xml_attr(new_name)}"'

    return re.sub(r'\bcolor="([^"]*)"', _one, _read_editable_text(path)), count


@dataclass
class ColorRenameResult:
    """Outcome of :func:`apply_color_rename`."""

    old_name: str
    new_name: str
    color_rgb_path: Optional[Path] = None
    colors_ini_replacements: int = 0
    controls_xml_replacements: int = 0
    backup_paths: list[Path] = field(default_factory=list)
    dry_run: bool = False


def apply_color_rename(
    config: Config,
    old_name: str,
    new_name: str,
    new_r: Optional[int] = None,
    new_g: Optional[int] = None,
    new_b: Optional[int] = None,
    dry_run: bool = True,
    backup: bool = True,
) -> ColorRenameResult:
    """Rename (and optionally recolor) a named color across all LEDBlinky files.

    The three files touched in order:

    1. ``Color-RGB.ini`` — the entry is renamed; R,G,B updated when provided.
    2. ``Colors.ini`` — every line whose value is exactly ``old_name`` is
       updated to ``new_name``.
    3. ``LEDBlinkyControls.xml`` — every ``color="<old_name>"`` attribute is
       updated to ``color="<new_name>"``.

    Parameters
    ----------
    new_r, new_g, new_b:
        New intensity values (0-48).  Pass ``None`` to keep the existing
        values (rename-only, no recolor).

    Raises
    ------
    ValueError
        If ``ledblinky_dir`` is not configured, ``Color-RGB.ini`` is absent,
        ``old_name`` is not found in the file, or ``new_name`` is one
        :func:`add_color` would refuse.
    """
    # Validate new RGB values are within the 0-48 intensity range
    for _ch, _val in (("R", new_r), ("G", new_g), ("B", new_b)):
        if _val is not None and not (0 <= _val <= 48):
            raise ValueError(
                f"{_ch} value {_val} is outside the valid 0-48 intensity range "
                f"(LedBlinky uses 0-48, not 0-255). "
                f"Use --hex for standard 8-bit hex input."
            )

    result = ColorRenameResult(
        old_name=old_name, new_name=new_name, dry_run=dry_run
    )

    if not config.ledblinky_dir:
        raise ValueError(
            "ledblinky_dir not configured. "
            "Run: spindoctor config set ledblinky_dir <path>"
        )
    base = Path(config.ledblinky_dir)

    # ── 1. Color-RGB.ini ─────────────────────────────────────────────────────
    color_rgb_path = base / COLOR_RGB_NAME
    result.color_rgb_path = color_rgb_path
    if not color_rgb_path.exists():
        raise ValueError(f"{COLOR_RGB_NAME} not found at {color_rgb_path}")

    header, entries = parse_color_rgb_ini(color_rgb_path)
    names = [e.name for e in entries]
    if old_name not in names:
        raise ValueError(
            f"Color '{old_name}' not found in {COLOR_RGB_NAME}. "
            f"Available: {', '.join(names)}"
        )
    if new_name != old_name:
        new_name = _validate_new_color_name(new_name, [n for n in names if n != old_name])
        result.new_name = new_name

    updated_entries = [
        ColorEntry(
            name=new_name,
            r=new_r if new_r is not None else e.r,
            g=new_g if new_g is not None else e.g,
            b=new_b if new_b is not None else e.b,
        )
        if e.name == old_name
        else e
        for e in entries
    ]

    # ── 2. Pre-compute replacements (safe, no writes yet) ────────────────────
    # A recolor that keeps the name changes only Color-RGB.ini: the other two
    # files refer to colors by name, so "renaming" Red to Red would rewrite
    # (and back up) every reference for nothing.
    colors_ini_path = ledblinky_file(base, COLORS_INI_NAME)
    controls_xml_path = base / CONTROLS_XML_NAME
    new_colors_ini_text, colors_ini_count = "", 0
    new_controls_xml_text, controls_xml_count = "", 0
    if new_name != old_name:
        new_colors_ini_text, colors_ini_count = _replace_color_in_colors_ini(
            colors_ini_path, old_name, new_name
        )
        new_controls_xml_text, controls_xml_count = _replace_color_in_controls_xml(
            controls_xml_path, old_name, new_name
        )
    result.colors_ini_replacements = colors_ini_count

    result.controls_xml_replacements = controls_xml_count

    if dry_run:
        return result

    # ── 3. Write with backups ─────────────────────────────────────────────────
    with one_change(f"Color {old_name}" if new_name == old_name else f"Color {old_name}, now {new_name}"):
        _bd = _config_backup_dir(config)
        if backup:
            bp = _backup(color_rgb_path, _bd)
            if bp:
                result.backup_paths.append(bp)
        originals = _read_brightness_record(color_rgb_path)
        record = dict(originals)
        record.pop(new_name.lower(), None)      # of an earlier color of that name
        if old_name.lower() in originals and (new_r, new_g, new_b) == (None, None, None):
            record[new_name.lower()] = originals[old_name.lower()]
        if record != originals:
            _write_brightness_record(color_rgb_path, record)
        write_color_rgb_ini(header, updated_entries, color_rgb_path)

        if colors_ini_count > 0:
            if backup and colors_ini_path.exists():
                bp = _backup(colors_ini_path, _bd)
                if bp:
                    result.backup_paths.append(bp)
            _write_windows_text(colors_ini_path, new_colors_ini_text)

        if controls_xml_count > 0:
            if backup and controls_xml_path.exists():
                bp = _backup(controls_xml_path, _bd)
                if bp:
                    result.backup_paths.append(bp)
            _write_windows_text(controls_xml_path, new_controls_xml_text)

    return result


@dataclass
class ColorAddResult:
    """Outcome of :func:`add_color`."""

    name: str
    r: int
    g: int
    b: int
    dry_run: bool = False
    color_rgb_path: Optional[Path] = None
    backup_path: Optional[Path] = None


#: Characters that would break the ``Name=R,G,B`` INI line, a color lookup, or
#: a ``color="..."`` attribute in LEDBlinkyControls.xml.
_COLOR_NAME_BAD_CHARS = set("=,;[]\"&<>\r\n\t")


def _validate_new_color_name(name: str, existing: "list[str]") -> str:
    """Validate a proposed new color name; return the cleaned name or raise."""
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("Color name must not be empty.")
    if not any(ch.isalnum() for ch in cleaned):
        raise ValueError(f"Color name '{name}' needs at least one letter or digit.")
    bad = sorted(set(cleaned) & _COLOR_NAME_BAD_CHARS)
    if bad:
        raise ValueError(
            f"Color name '{name}' contains characters that aren't allowed "
            f"in LEDBlinky's files: {' '.join(repr(c) for c in bad)}."
        )
    lower = {e.lower() for e in existing}
    if cleaned.lower() in lower:
        raise ValueError(
            f"A color named '{cleaned}' already exists. Pick a different name, "
            f"or change the existing one."
        )
    return cleaned


def add_color(
    config: Config,
    name: str,
    r: int,
    g: int,
    b: int,
    dry_run: bool = True,
    backup: bool = True,
) -> ColorAddResult:
    """Add a brand-new named color to ``Color-RGB.ini``.

    ``r``/``g``/``b`` are LedBlinky intensities (0-48). The name must be unique
    (case-insensitive) and free of the characters that would break the
    ``Name=R,G,B`` line. A timestamped ``.bak`` of ``Color-RGB.ini`` is written
    before the change. Complements :func:`apply_color_rename`, which can only
    change an *existing* color.

    Raises ``ValueError`` if ``ledblinky_dir`` is unset, ``Color-RGB.ini`` is
    missing, the name is invalid/duplicate, or a channel is outside 0-48.
    """
    for ch, val in (("R", r), ("G", g), ("B", b)):
        if not (0 <= val <= 48):
            raise ValueError(
                f"{ch} value {val} is outside the valid 0-48 intensity range "
                f"(LedBlinky uses 0-48, not 0-255). Use --hex for 8-bit hex input."
            )
    if not config.ledblinky_dir:
        raise ValueError(
            "ledblinky_dir not configured. Run: spindoctor config set ledblinky_dir <path>"
        )
    color_rgb_path = Path(config.ledblinky_dir) / COLOR_RGB_NAME
    if not color_rgb_path.exists():
        raise ValueError(f"{COLOR_RGB_NAME} not found at {color_rgb_path}")

    header, entries = parse_color_rgb_ini(color_rgb_path)
    cleaned = _validate_new_color_name(name, [e.name for e in entries])

    result = ColorAddResult(name=cleaned, r=r, g=g, b=b, dry_run=dry_run,
                            color_rgb_path=color_rgb_path)
    if dry_run:
        return result

    originals = _read_brightness_record(color_rgb_path)
    if backup:
        result.backup_path = _backup(color_rgb_path, _config_backup_dir(config), before=f"New color {cleaned}")
    if originals.pop(cleaned.lower(), None):
        # Of an earlier color of that name: it would pass this one off as dimmed.
        _write_brightness_record(color_rgb_path, originals)
    write_color_rgb_ini(header, entries + [ColorEntry(cleaned, r, g, b)], color_rgb_path)
    return result


# ─── Colors.ini normalization ─────────────────────────────────────────────────

# Regex matching SpinDoctor-generated hex button keys: ledcolor1, ledcolor2, …
_LEDCOLOR_RE = re.compile(r"^ledcolor(\d+)$", re.IGNORECASE)

# Other legacy hex-value keys → canonical P1_ names
_LEGACY_KEY_MAP: dict[str, str] = {
    "joystick": "P1_JOYSTICK",
    "start":    "P1_START",
    "coin":     "P1_COIN",
}


def _is_hex_color(val: str) -> bool:
    """Return ``True`` if *val* is a bare 6-character hex string (``FF0000``)."""
    return bool(re.fullmatch(r"[0-9A-Fa-f]{6}", val))


def _nearest_color_name(hex_code: str, palette: "list[ColorEntry]") -> str:
    """Return the palette entry name closest to *hex_code* (``RRGGBB``) in RGB space.

    Distance is Euclidean in 0-255 space; ties broken by palette insertion order.
    An exact match short-circuits the search immediately.
    """
    r = int(hex_code[0:2], 16)
    g = int(hex_code[2:4], 16)
    b = int(hex_code[4:6], 16)
    best_name = palette[0].name
    best_dist: float = float("inf")
    for entry in palette:
        er = round(entry.r / 48 * 255)
        eg = round(entry.g / 48 * 255)
        eb = round(entry.b / 48 * 255)
        dist = (r - er) ** 2 + (g - eg) ** 2 + (b - eb) ** 2
        if dist < best_dist:
            best_dist = dist
            best_name = entry.name
        if dist == 0:
            break  # exact match — stop early
    return best_name


def _color_namer(palette: "list[ColorEntry]") -> "Callable[[str], str]":
    """:func:`_nearest_color_name` in *palette*, remembering each color's answer:
    thousands of games share a handful of colors."""
    return lru_cache(maxsize=None)(partial(_nearest_color_name, palette=palette))


@dataclass
class NormalizeResult:
    """Return value from :func:`normalize_colors_ini`."""

    colors_ini_path: Optional[Path] = None
    sections_converted: int = 0
    keys_converted: int = 0
    backup_path: Optional[Path] = None
    dry_run: bool = False
    # Per-section detail for --verbose: (section_name, [(old_key, new_key, color_name), ...])
    converted_details: "list[tuple[str, list[tuple[str, str, str]]]]" = field(default_factory=list)


def normalize_colors_ini(
    config,
    dry_run: bool = True,
    backup: bool = True,
) -> NormalizeResult:
    """Convert hex-format ``Colors.ini`` entries to named ``P1_*`` format.

    SpinDoctor generates ``Colors.ini`` sections using bare hex values::

        [powerins]
        ledcolor1=FF0000
        ledcolor2=FFFF00
        joystick=FFFFFF
        start=FFFFFF
        coin=FF8000

    The preferred (LedBlinky-native) form uses named colors::

        [powerins]
        P1_BUTTON1=Red
        P1_BUTTON2=Yellow
        P1_JOYSTICK=White
        P1_START=White
        P1_COIN=Orange

    This function rewrites every section that contains convertible hex-format
    keys using nearest-color matching against ``Color-RGB.ini``.  Sections
    that already use named keys (``P1_BUTTON1=White``) are left **completely
    untouched**.

    Key mapping
    -----------
    ``ledcolor1`` → ``P1_BUTTON1``, ``ledcolor2`` → ``P1_BUTTON2``, …
    ``joystick``  → ``P1_JOYSTICK``,  ``start`` → ``P1_START``,
    ``coin``      → ``P1_COIN``

    Any other key whose value happens to be a 6-char hex string is left alone
    (only the explicitly mapped keys are converted).

    Raises
    ------
    ValueError
        If ``ledblinky_dir`` is not configured, or ``Colors.ini`` /
        ``Color-RGB.ini`` is absent or empty.
    """
    result = NormalizeResult(dry_run=dry_run)

    if not config.ledblinky_dir:
        raise ValueError(
            "ledblinky_dir not configured. "
            "Run: spindoctor config set ledblinky_dir <path>"
        )
    base = Path(config.ledblinky_dir)

    colors_ini_path = ledblinky_file(base, COLORS_INI_NAME)
    result.colors_ini_path = colors_ini_path
    if not colors_ini_path.exists():
        raise ValueError(f"Colors.ini not found at {colors_ini_path}")

    color_rgb_path = base / COLOR_RGB_NAME
    if not color_rgb_path.exists():
        raise ValueError(f"{COLOR_RGB_NAME} not found at {color_rgb_path}")

    _, palette = parse_color_rgb_ini(color_rgb_path)
    if not palette:
        raise ValueError(f"{COLOR_RGB_NAME} contains no color entries")
    name_color = _color_namer(palette)

    text = _read_editable_text(colors_ini_path)
    lines = text.splitlines(keepends=True)

    # key_changes accumulates (old_key, new_key, color_name) per converted line
    def _flush(
        buf: "list[str]", has_hex: bool
    ) -> "tuple[list[str], int, int, list[tuple[str, str, str]]]":
        """Rewrite *buf* if *has_hex*; return (lines, secs_delta, keys_delta, key_changes)."""
        if not has_hex:
            return buf, 0, 0, []
        new_buf: list[str] = []
        kc = 0
        key_changes: "list[tuple[str, str, str]]" = []
        for ln in buf:
            stripped = ln.rstrip("\r\n")
            eol = ln[len(stripped):]
            if "=" in stripped and not stripped.lstrip().startswith(";"):
                key_s, _, val_s = stripped.partition("=")
                key_s = key_s.strip()
                val_s = val_s.strip()
                if _is_hex_color(val_s):
                    m = _LEDCOLOR_RE.match(key_s)
                    if m:
                        new_key = f"P1_BUTTON{m.group(1)}"
                        color_name = name_color(val_s)
                        new_buf.append(f"{new_key}={color_name}{eol}")
                        key_changes.append((key_s, new_key, color_name))
                        kc += 1
                        continue
                    mapped = _LEGACY_KEY_MAP.get(key_s.lower())
                    if mapped:
                        color_name = name_color(val_s)
                        new_buf.append(f"{mapped}={color_name}{eol}")
                        key_changes.append((key_s, mapped, color_name))
                        kc += 1
                        continue
            new_buf.append(ln)
        return new_buf, 1, kc, key_changes

    out_lines: list[str] = []
    section_buffer: list[str] = []
    current_section_name: str = ""
    section_has_hex = False
    sections_converted = 0
    keys_converted = 0
    converted_details: "list[tuple[str, list[tuple[str, str, str]]]]" = []

    for line in lines:
        stripped = line.rstrip("\r\n")
        if stripped.startswith("[") and stripped.endswith("]") and len(stripped) > 2:
            # Flush the previous section
            if section_buffer:
                flushed, sc, kc, kchanges = _flush(section_buffer, section_has_hex)
                out_lines.extend(flushed)
                sections_converted += sc
                keys_converted += kc
                if kchanges:
                    converted_details.append((current_section_name, kchanges))
            # Start a new section
            current_section_name = stripped[1:-1]
            section_buffer = [line]
            section_has_hex = False
        elif section_buffer:
            # Detect whether this section needs conversion
            if "=" in stripped and not stripped.lstrip().startswith(";"):
                k, _, v = stripped.partition("=")
                k = k.strip()
                v = v.strip()
                if _is_hex_color(v) and (
                    _LEDCOLOR_RE.match(k) or k.lower() in _LEGACY_KEY_MAP
                ):
                    section_has_hex = True
            section_buffer.append(line)
        else:
            # Lines before the first section header
            out_lines.append(line)

    # Flush the final section
    if section_buffer:
        flushed, sc, kc, kchanges = _flush(section_buffer, section_has_hex)
        out_lines.extend(flushed)
        sections_converted += sc
        keys_converted += kc
        if kchanges:
            converted_details.append((current_section_name, kchanges))

    result.sections_converted = sections_converted
    result.keys_converted = keys_converted
    result.converted_details = converted_details

    if keys_converted > 0 and not dry_run:
        if backup:
            result.backup_path = _backup(colors_ini_path, _config_backup_dir(config), before="Convert old colors")
        _write_windows_text(colors_ini_path, "".join(out_lines))

    return result


# ─── Colors.ini default-entry fill ────────────────────────────────────────────

@dataclass
class FillDefaultsResult:
    """Return value from :func:`fill_default_colors`."""

    colors_ini_path: Optional[Path] = None
    roms_checked: int = 0
    roms_added: int = 0
    roms_overridden: int = 0      # existing uniform sections updated
    roms_skipped_mixed: int = 0   # existing mixed-color sections left untouched
    backup_path: Optional[Path] = None
    dry_run: bool = False
    added_rom_names: "list[str]" = field(default_factory=list)
    overridden_rom_names: "list[str]" = field(default_factory=list)
    #: Of those, the games that have another color now: {that color: how many}.
    overridden_colors: "dict[str, int]" = field(default_factory=dict)
    #: New entries for games on a wheel LEDBlinky reads Colors.ini for
    #: (:func:`is_mame_named`); the others light nothing by themselves.
    roms_added_mame: int = 0
    #: Changed entries, new or not, for games on no such wheel.
    roms_not_mame: int = 0

    @property
    def colors_lost(self) -> str:
        """The colors an override replaces, as "Red (2), Blue (1)"."""
        most_first = sorted(self.overridden_colors.items(), key=lambda kv: (-kv[1], kv[0]))
        return ", ".join(f"{color} ({n})" for color, n in most_first)


# ── fill-defaults helpers ──────────────────────────────────────────────────────

#: Matches P{n}_BUTTON{i}, P{n}_JOYSTICK, P{n}_START, P{n}_COIN (all players).
_PLAYER_KEY_RE = re.compile(
    r"^P(\d+)_(BUTTON\d+|JOYSTICK|START|COIN)\s*=\s*(.*?)\s*$",
    re.IGNORECASE,
)


def _split_ini_by_sections(
    text: str,
) -> "list[tuple[Optional[str], Optional[str], list[str]]]":
    """Split INI text into ``(section_name, original_header_line, body_lines)`` tuples.

    The very first tuple has ``section_name=None`` and ``header_line=None``
    for any content that precedes the first ``[header]`` line.  Each
    ``body_lines`` list contains the raw lines (with original line endings)
    that belong to that section, *excluding* the header line itself.
    """
    result: "list[tuple[Optional[str], Optional[str], list[str]]]" = []
    current_name: Optional[str] = None
    current_header: Optional[str] = None
    current_lines: "list[str]" = []

    for line in text.splitlines(keepends=True):
        m = re.match(r"^[ \t]*\[([^\]]+)\]", line.rstrip("\r\n"))
        if m:
            result.append((current_name, current_header, current_lines))
            current_name = m.group(1).strip()
            current_header = line
            current_lines = []
        else:
            current_lines.append(line)

    result.append((current_name, current_header, current_lines))
    return result


def _end_last_line(text: str) -> str:
    """*text* with its last line ended, so a line added after it starts on its own."""
    if not text or text.endswith("\n"):
        return text
    return text + ("\r\n" if "\r\n" in text else "\n")


_INI_KEY_LINE_RE = re.compile(r"^(\s*([^=;#\s][^=]*?)\s*=[ \t]*)([^\r\n]*?)([ \t]*[\r\n]*)$")


def _set_section_keys(
    text: str,
    wanted: "Callable[[str, dict[str, str]], dict[str, str]]",
) -> "tuple[str, list[str]]":
    """Set keys in the sections of INI *text* and leave every other line alone.

    *wanted* is given a section's name and its keys (upper case → value) and
    returns the keys to set there. A key the section has is changed where it
    stands; the others are added after its last line. Two sections of one name
    are each edited, so it doesn't matter which of them a program reads.

    Returns the new text and the names of the sections that changed.
    """
    sections = _split_ini_by_sections(_end_last_line(text))
    newline = "\r\n" if "\r\n" in text else "\n"
    parts: "list[str]" = []
    changed: "list[str]" = []
    for name, header, body in sections:
        if name is None or header is None:
            parts.extend(body)
            continue
        found = [_INI_KEY_LINE_RE.match(line) for line in body]
        have = {m.group(2).upper(): m.group(3) for m in found if m}
        values = {key.upper(): (key, value) for key, value in wanted(name, have).items()}
        lines: "list[str]" = []
        for line, m in zip(body, found):
            if m and m.group(2).upper() in values:
                value = values[m.group(2).upper()][1]
                if m.group(3) != value:
                    line = m.group(1) + value + m.group(4)
            lines.append(line)
        end = len(lines)
        while end and not lines[end - 1].strip():
            end -= 1
        lines[end:end] = [f"{key}={value}{newline}"
                          for upper, (key, value) in values.items() if upper not in have]
        if lines != body:
            changed.append(name)
        parts.append(header)
        parts.extend(lines)
    return ("".join(parts) if changed else text), changed


def _uniform_section_color(body_lines: "list[str]") -> "Optional[str]":
    """Return the single color if **every** ``P*_BUTTON/JOYSTICK/START/COIN``
    key in *body_lines* shares the same value.

    Returns ``None`` when the colors are mixed, or when there are no matching
    keys at all (can't determine uniformity for an empty / hex-only section).
    """
    values: "set[str]" = set()
    for line in body_lines:
        m = _PLAYER_KEY_RE.match(line.strip())
        if m:
            values.add(m.group(3))  # the value after "="
    if len(values) == 1:
        return values.pop()
    return None


def _rewrite_section_body(
    body_lines: "list[str]",
    new_color: str,
    n_players: int,
    n_buttons: int,
    admin_player: int,
    admin_buttons: int,
    admin_color: str,
    no_add_keys: bool,
) -> "list[str]":
    """Return *body_lines* with every ``P*_BUTTON/JOYSTICK/START/COIN``
    value replaced by *new_color* (or *admin_color* for the admin player).

    When *no_add_keys* is ``False``, any missing keys (up to ``n_players ×
    n_buttons`` plus optional admin block) are **appended** before trailing
    blank lines so the section stays compact.

    When *no_add_keys* is ``True``, only existing keys are updated — no new
    keys are inserted.
    """
    result: "list[str]" = []
    existing_upper: "set[str]" = set()

    for line in body_lines:
        stripped = line.strip()
        m = _PLAYER_KEY_RE.match(stripped)
        if m:
            key_full = f"P{m.group(1)}_{m.group(2)}"
            p_num = int(m.group(1))
            upper_key = key_full.upper()
            existing_upper.add(upper_key)
            color = (
                admin_color
                if admin_buttons > 0 and p_num == admin_player
                else new_color
            )
            # Preserve original line ending
            ending = "\r\n" if line.endswith("\r\n") else "\n"
            result.append(f"{key_full}={color}{ending}")
        else:
            result.append(line)

    if no_add_keys:
        return result

    # Build the list of keys to add (preserving the generated ordering)
    to_add: "list[str]" = []
    for p in range(1, n_players + 1):
        px = f"P{p}"
        for i in range(1, n_buttons + 1):
            if f"{px}_BUTTON{i}".upper() not in existing_upper:
                to_add.append(f"{px}_BUTTON{i}={new_color}\n")
        for suffix in ("JOYSTICK", "START", "COIN"):
            if f"{px}_{suffix}".upper() not in existing_upper:
                to_add.append(f"{px}_{suffix}={new_color}\n")
    if admin_buttons > 0:
        ap = f"P{admin_player}"
        for i in range(1, admin_buttons + 1):
            if f"{ap}_BUTTON{i}".upper() not in existing_upper:
                to_add.append(f"{ap}_BUTTON{i}={admin_color}\n")
        for suffix in ("COIN", "START"):
            if f"{ap}_{suffix}".upper() not in existing_upper:
                to_add.append(f"{ap}_{suffix}={admin_color}\n")

    if not to_add:
        return result

    # Insert additions before any trailing blank lines to keep structure tidy
    insert_idx = len(result)
    while insert_idx > 0 and result[insert_idx - 1].strip() == "":
        insert_idx -= 1
    for addition in reversed(to_add):
        result.insert(insert_idx, addition)

    return result


def _rewrite_colors_ini_with_overrides(
    text: str,
    roms_to_override: "set[str]",
    new_color: str,
    n_players: int,
    n_buttons: int,
    admin_player: int,
    admin_buttons: int,
    admin_color: str,
    no_add_keys: bool,
) -> "tuple[str, int]":
    """Rewrite *text* (a full Colors.ini) so that every section whose name is
    in *roms_to_override* has its player-button values replaced in-place.

    Returns ``(new_text, count_of_sections_updated)``.
    """
    sections = _split_ini_by_sections(_end_last_line(text))
    parts: "list[str]" = []
    updated = 0

    for section_name, header_line, body_lines in sections:
        if section_name is None:
            # Content before the first [header] — preserve verbatim
            parts.extend(body_lines)
            continue

        assert header_line is not None  # guaranteed when section_name is set
        parts.append(header_line)

        if section_name in roms_to_override:
            new_body = _rewrite_section_body(
                body_lines,
                new_color,
                n_players,
                n_buttons,
                admin_player,
                admin_buttons,
                admin_color,
                no_add_keys,
            )
            parts.extend(new_body)
            updated += 1
        else:
            parts.extend(body_lines)

    return "".join(parts), updated


def fill_default_colors(
    config: Config,
    default_color: str = "White",
    n_buttons: int = 6,
    n_players: int = 1,
    admin_buttons: int = 0,
    admin_color: str = "White",
    override_uniform: bool = False,
    no_add_keys: bool = False,
    system: Optional[str] = None,
    dry_run: bool = True,
    backup: bool = True,
) -> FillDefaultsResult:
    """Add default ``Colors.ini`` entries for ROMs that have no LED mapping yet.

    SpinDoctor's ``ledblinky generate`` populates ``Colors.ini`` from MAME
    data.  This function appends a uniform default entry for every ROM in the
    HyperSpin databases that is not already covered.  LEDBlinky reads
    ``Colors.ini`` only for wheels with MAME in the name: for any other wheel
    the entries are there for ``ledblinky profiles``, which sets its lights up
    in ``LEDBlinkyControls.xml``.

    With ``n_players=2`` and ``n_buttons=8`` each generated entry looks like::

        [rom_name]
        P1_BUTTON1=White
        ...
        P1_BUTTON8=White
        P1_JOYSTICK=White
        P1_START=White
        P1_COIN=White
        P2_BUTTON1=White
        ...
        P2_BUTTON8=White
        P2_JOYSTICK=White
        P2_START=White
        P2_COIN=White

    If ``admin_buttons > 0`` an additional admin block is appended using the
    next available player number (``n_players + 1``) with ``admin_color``::

        P3_BUTTON1=Green
        ...
        P3_BUTTON6=Green
        P3_COIN=Green
        P3_START=Green

    **Overriding existing uniform entries** (``override_uniform=True``):

    When *override_uniform* is ``True``, ROMs that already have a section in
    ``Colors.ini`` are also examined.  If **every** ``P*_BUTTON/JOYSTICK/START/
    COIN`` key in that section has the **same** value (i.e. the entry is
    uniform), that section is updated in-place with *default_color*.  Sections
    with mixed colors are left completely untouched — only all-the-same entries
    qualify for override.

    The ``no_add_keys`` flag (only meaningful with ``override_uniform=True``)
    controls whether missing button keys are added:

    * ``no_add_keys=False`` (default): override the existing values **and**
      fill in any missing ``P*_BUTTON`` / ``JOYSTICK`` / ``START`` / ``COIN``
      keys up to the requested ``n_players × n_buttons`` count.
    * ``no_add_keys=True``: **only** replace the values of keys that are
      already present — do not add any new keys.  Use this when a section
      intentionally has fewer buttons (e.g. a 3-button game) and you don't
      want to extend it.

    Synthetic wheels (Favorites, Recently Played, Most Played) are included in
    the scan so that games that appear only in those wheels also receive a
    default entry.  Because ``Colors.ini`` is keyed by ROM name (not by
    system), any ROM whose name already appears in a real-system entry is
    automatically covered for synthetic wheels too.

    Parameters
    ----------
    default_color:
        Named color from ``Color-RGB.ini`` to assign to every player button.
        Defaults to ``"White"``.
    n_buttons:
        Number of ``P{n}_BUTTON`` entries to generate per player (1-8).
        Defaults to 6.
    n_players:
        Number of player blocks to generate (1-4).  Blocks are always
        mirrored — every player gets the same ``default_color``.  Defaults to 1.
    admin_buttons:
        Number of extra "admin/cabinet" button entries to add using the next
        player slot (``n_players + 1``).  0 disables the admin block.
    admin_color:
        Named color for the admin button block.  Validated against
        ``Color-RGB.ini`` the same as ``default_color``.
    override_uniform:
        When ``True``, existing sections where all button colors are identical
        are updated with *default_color*.  Mixed-color sections are never
        modified.  Defaults to ``False``.
    no_add_keys:
        Only meaningful when *override_uniform* is ``True``.  When ``True``,
        only update values of **already-present** keys; do not add new
        ``P*_BUTTON``, ``JOYSTICK``, ``START``, or ``COIN`` keys.  Defaults
        to ``False``.
    system:
        If given, only process ROMs for this one system.  By default all
        systems (including synthetic wheels) are processed.

    Raises
    ------
    ValueError
        If ``ledblinky_dir`` or ``databases_dir`` is not configured,
        ``Colors.ini`` is absent, or *system* has no database.
    """
    from difflib import get_close_matches

    from .config import get_systems
    from .database import find_database, read_games

    result = FillDefaultsResult(dry_run=dry_run)

    if not config.ledblinky_dir:
        raise ValueError(
            "ledblinky_dir not configured. "
            "Run: spindoctor config set ledblinky_dir <path>"
        )
    if not config.databases_dir or not Path(config.databases_dir).exists():
        raise ValueError(
            "databases_dir not configured or not found. "
            "Run: spindoctor config set databases_dir <path>"
        )

    colors_ini_path = ledblinky_file(config.ledblinky_dir, COLORS_INI_NAME)
    result.colors_ini_path = colors_ini_path
    if not colors_ini_path.exists():
        raise ValueError(f"Colors.ini not found at {colors_ini_path}")

    # Validate color names against Color-RGB.ini palette
    color_rgb_path = Path(config.ledblinky_dir) / COLOR_RGB_NAME
    if color_rgb_path.exists():
        _, palette = parse_color_rgb_ini(color_rgb_path)
        valid_names = {e.name for e in palette}
        for label, color in (("default", default_color), ("admin", admin_color)):
            if color not in valid_names:
                raise ValueError(
                    f"{label.capitalize()} color '{color}' not found in "
                    f"{COLOR_RGB_NAME}. Available: {', '.join(sorted(valid_names))}"
                )

    n_buttons = max(1, min(8, n_buttons))
    n_players = max(1, min(4, n_players))
    admin_buttons = max(0, admin_buttons)
    admin_player = n_players + 1  # e.g. P3 when n_players=2

    # Read existing Colors.ini sections (strip whitespace from names to be safe)
    existing_text = _read_editable_text(colors_ini_path)
    existing_sections: set[str] = {
        m.strip()
        for m in re.findall(r"^\[([^\]]+)\]", existing_text, re.MULTILINE)
    }

    # Pre-parse section bodies for the override path (only when needed)
    if override_uniform:
        _ini_sections = _split_ini_by_sections(existing_text)
        _section_bodies: "dict[str, list[str]]" = {
            name: lines
            for name, _hdr, lines in _ini_sections
            if name is not None
        }
    else:
        _section_bodies = {}

    # Discover which systems to scan — include synthetic wheels so games that
    # only appear in Favorites / Recently Played / Most Played are covered too.
    if system:
        systems_to_scan = [system]
        if find_database(system, Path(config.databases_dir)) is None:
            wheels = {s.lower(): s for s in get_systems(config)}
            near = get_close_matches(system.lower(), list(wheels), n=1)
            raise ValueError(f"No wheel named {system!r} has a database in {config.databases_dir}"
                             + (f" (did you mean {wheels[near[0]]}?)." if near else "."))
    else:
        systems_to_scan = list(get_systems(config))
    on_mame_wheel: "set[str]" = set()

    new_entries: list[str] = []
    new_entry_names: list[str] = []
    roms_to_override: "set[str]" = set()
    _seen_override_check: "set[str]" = set()  # prevent double-counting across systems
    roms_checked = 0

    for sys_name in systems_to_scan:
        db_path = find_database(sys_name, Path(config.databases_dir))
        if db_path is None:
            continue
        try:
            games = read_games(sys_name, Path(config.databases_dir)).games
        except Exception:
            continue
        if is_mame_named(sys_name):
            on_mame_wheel.update(games)
        for rom_name in games:
            roms_checked += 1
            if rom_name in existing_sections:
                # ROM already has a Colors.ini section.  Check for override.
                if override_uniform and rom_name not in _seen_override_check:
                    _seen_override_check.add(rom_name)
                    body = _section_bodies.get(rom_name, [])
                    color_now = _uniform_section_color(body)
                    if color_now is not None:
                        roms_to_override.add(rom_name)
                        if color_now.lower() != default_color.lower():
                            result.overridden_colors[color_now] = result.overridden_colors.get(color_now, 0) + 1
                    else:
                        result.roms_skipped_mixed += 1
                continue
            # ROM has no section at all — build a full default entry
            lines = [f"[{rom_name}]"]
            for p in range(1, n_players + 1):
                prefix = f"P{p}"
                for i in range(1, n_buttons + 1):
                    lines.append(f"{prefix}_BUTTON{i}={default_color}")
                lines.append(f"{prefix}_JOYSTICK={default_color}")
                lines.append(f"{prefix}_START={default_color}")
                lines.append(f"{prefix}_COIN={default_color}")
            # Admin/cabinet button block (optional)
            if admin_buttons > 0:
                ap = f"P{admin_player}"
                for i in range(1, admin_buttons + 1):
                    lines.append(f"{ap}_BUTTON{i}={admin_color}")
                lines.append(f"{ap}_COIN={admin_color}")
                lines.append(f"{ap}_START={admin_color}")
            lines.append("")  # blank line between sections
            new_entries.append("\n".join(lines))
            new_entry_names.append(rom_name)
            # Mark as seen so a ROM appearing in multiple system databases
            # is only emitted once (Colors.ini does not support duplicate sections).
            existing_sections.add(rom_name)

    result.roms_checked = roms_checked
    result.roms_added = len(new_entries)
    result.roms_overridden = len(roms_to_override)
    result.added_rom_names = new_entry_names
    result.roms_added_mame = sum(rom in on_mame_wheel for rom in new_entry_names)
    result.roms_not_mame = sum(rom not in on_mame_wheel for rom in [*new_entry_names, *roms_to_override])
    result.overridden_rom_names = sorted(roms_to_override)

    needs_write = bool(new_entries) or bool(roms_to_override)

    if needs_write and not dry_run:
        if backup:
            result.backup_path = _backup(colors_ini_path, _config_backup_dir(config), before="Fill in colors")

        if roms_to_override:
            new_text, _ = _rewrite_colors_ini_with_overrides(
                existing_text,
                roms_to_override,
                default_color,
                n_players,
                n_buttons,
                admin_player,
                admin_buttons,
                admin_color,
                no_add_keys,
            )
        else:
            new_text = existing_text

        if new_entries:
            separator = "\n" if new_text.endswith("\n") else "\n\n"
            new_text = new_text + separator + "\n".join(new_entries)

        _write_windows_text(colors_ini_path, new_text)

    return result


# ─── Color-RGB.ini brightness scaling ─────────────────────────────────────────


@dataclass
class BrightnessResult:
    """Return value from :func:`scale_colors_brightness`."""

    dry_run: bool
    color_rgb_path: Optional[Path] = None
    colors_scaled: int = 0
    backup_path: Optional[Path] = None
    scale_pct: float = 100.0
    first_time: bool = False     # no original colors were kept before this run
    # Per-color detail for --verbose: (name, old_r,g,b, new_r,g,b)
    color_changes: "list[tuple[str, int, int, int, int, int, int]]" = field(default_factory=list)


#: SpinDoctor's record beside Color-RGB.ini of the colors it dimmed: per color
#: (lower case) its ``original`` and every value it has had from SpinDoctor
#: since, as ``written``: a copy of the palette from any of them can be put back.
#: 50% of a color can't be turned back into it, and 0% leaves nothing at all.
BRIGHTNESS_RECORD = "spindoctor-brightness.json"


def _read_brightness_record(color_rgb_path: Path) -> "dict[str, dict]":
    path = color_rgb_path.with_name(BRIGHTNESS_RECORD)
    try:
        colors = json.loads(path.read_text(encoding="utf-8"))["colors"]
        return {name: {"original": [int(v) for v in entry["original"]], "written": list(entry["written"])}
                for name, entry in colors.items()}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError(
            f"SpinDoctor keeps your original colors in {path}, and it can't be read, so nothing was "
            "changed. Close any program that has it open. If it is damaged, delete it: the colors "
            "are then used as they are now."
        ) from exc


def _write_brightness_record(color_rgb_path: Path, colors: "dict[str, dict]") -> None:
    data = json.dumps({"colors": colors}, indent=1).encode("utf-8")
    atomic_write_bytes(color_rgb_path.with_name(BRIGHTNESS_RECORD), data)


def scale_colors_brightness(
    config: Config,
    scale_pct: float,
    dry_run: bool = True,
    backup: bool = True,
) -> BrightnessResult:
    """Set the brightness of all ``Color-RGB.ini`` colors to a share of their own.

    ``scale_pct=100`` is every color as it was before SpinDoctor dimmed it,
    ``50`` is half of that, and ``0`` turns all buttons off.  The originals are
    kept in :data:`BRIGHTNESS_RECORD`, so any level can follow any other.  A
    color whose value isn't one SpinDoctor wrote was edited since: what it is
    now becomes its original.

    Parameters
    ----------
    scale_pct:
        Target brightness as a percentage (0–100).  Values above 100 are
        clamped to 100.
    dry_run:
        When ``True`` (default) no files are written.
    backup:
        When ``True`` (default) a timestamped backup of ``Color-RGB.ini`` is
        created before writing.

    Raises
    ------
    ValueError
        If ``ledblinky_dir`` is not configured, ``Color-RGB.ini`` is absent, or
        the record of the originals can't be read.
    """
    result = BrightnessResult(dry_run=dry_run, scale_pct=scale_pct)

    if not config.ledblinky_dir:
        raise ValueError(
            "ledblinky_dir not configured. "
            "Run: spindoctor config set ledblinky_dir <path>"
        )

    color_rgb_path = Path(config.ledblinky_dir) / COLOR_RGB_NAME
    if not color_rgb_path.exists():
        raise ValueError(f"{COLOR_RGB_NAME} not found at {color_rgb_path}")

    result.color_rgb_path = color_rgb_path

    header, entries = parse_color_rgb_ini(color_rgb_path)

    # Clamp scale to 0–100 %
    factor = max(0.0, min(1.0, scale_pct / 100.0))

    record = _read_brightness_record(color_rgb_path)
    result.first_time = not record
    scaled_entries = []
    keys: "set[str]" = set()
    for e in entries:
        now = [e.r, e.g, e.b]
        key = e.name.lower()
        while key in keys:
            key += "="      # a second color of this name; no name has a "="
        keys.add(key)
        known = record.get(key)
        if known is None or now not in known["written"]:
            known = record[key] = {"original": now, "written": [now]}
        new = [round(v * factor) for v in known["original"]]
        scaled_entries.append(ColorEntry(e.name, *new))
        if new not in known["written"]:
            known["written"].append(new)
    result.colors_scaled = len(scaled_entries)
    result.color_changes = [
        (e.name, old.r, old.g, old.b, e.r, e.g, e.b)
        for old, e in zip(entries, scaled_entries)
    ]

    if not dry_run:
        if backup:
            result.backup_path = _backup(color_rgb_path, _config_backup_dir(config),
                                         before=f"Brightness {factor * 100:.0f}%")
        _write_brightness_record(color_rgb_path, record)
        write_color_rgb_ini(header, scaled_entries, color_rgb_path)

    return result


# ─── Admin/cabinet button color override ──────────────────────────────────────


@dataclass
class AdminButtonPatchResult:
    """Return value from :func:`patch_admin_button_colors`."""

    dry_run: bool
    colors_ini_path: Optional[Path] = None
    sections_updated: int = 0
    backup_path: Optional[Path] = None
    admin_player: int = 0
    button_colors: list = field(default_factory=list)
    updated_section_names: "list[str]" = field(default_factory=list)


def _patch_admin_buttons_in_text(
    text: str,
    admin_player: int,
    button_colors: "list[str]",
) -> "tuple[str, list[str]]":
    """Update or insert ``P{admin_player}_BUTTON{i}=color`` in every INI section.

    Returns ``(new_text, modified_section_names)``.  Only
    ``P{admin_player}_BUTTON*`` keys are touched; all other lines are
    preserved verbatim.
    """
    admin_keys = {
        f"P{admin_player}_BUTTON{i}": color
        for i, color in enumerate(button_colors, start=1)
    }
    return _set_section_keys(text, lambda name, have: admin_keys)


# ─── In-game admin LED controls (LEDBlinkyControls.xml UI_* controls) ─────────
#
# The buttons that stay lit *during gameplay* on this cabinet are the MAME UI
# controls in the player-0 block of every <controlGroup> in
# LEDBlinkyControls.xml — NOT the Colors.ini ``P{n}_BUTTON`` keys that
# ``patch_admin_button_colors`` writes. Each is ``alwaysActive="1"`` (so it
# shows regardless of game input) with a ``color=`` that renders in-game:
#
#   UI_CANCEL  → the Exit button    (KEYCODE_ESC)
#   UI_PAUSE   → the Pause button   (KEYCODE_P)
#   UI_SELECT  → the Select button  (KEYCODE_ENTER)
#
# These are defined once per control group and repeated across every group, so
# a change is a global sweep of the whole XML.

#: Friendly name → LEDBlinkyControls.xml control name for the admin LED buttons.
ADMIN_LED_CONTROLS: "dict[str, str]" = {
    "exit": "UI_CANCEL",
    "pause": "UI_PAUSE",
    "select": "UI_SELECT",
}

# Some admin buttons (Search, the two mouse clicks) are not their own LED
# control — they light in-game only because their send-key is listed in another
# always-active control's ``inputCodes`` (e.g. Search's "/" rides on UI_PAUSE:
# ``inputCodes="KEYCODE_SLASH|KEYCODE_P"``, so pressing/lighting Pause also
# lights the Search button). Blanking one of these means removing just its
# keycode token from any always-active control that carries it — leaving the
# other buttons on that control (like Pause) untouched. friendly -> keycode.
ADMIN_LED_KEYCODES: "dict[str, str]" = {
    "search": "KEYCODE_SLASH",       # the Search button sends "/"
    "lmouse": "MOUSECODE_1_BUTTON1",  # left click
    "rmouse": "MOUSECODE_1_BUTTON2",  # right click
}


def _strip_admin_keycode_in_block(block: str, keycode: str) -> "tuple[str, int]":
    """Remove ``keycode`` from every always-active control's ``inputCodes`` in
    one control-group block, so the physical button that sends it goes dark
    in-game. Other keycodes on the same control are preserved. Returns
    ``(new_block, controls_changed)``."""
    changed = 0

    def _one(cm):
        nonlocal changed
        ctrl = cm.group(0)
        if 'alwaysActive="1"' not in ctrl:
            return ctrl
        im = re.search(r'inputCodes="([^"]*)"', ctrl)
        if not im:
            return ctrl
        tokens = im.group(1).split("|")
        if keycode not in tokens:
            return ctrl
        new_ic = "|".join(t for t in tokens if t != keycode)
        changed += 1
        return ctrl[: im.start(1)] + new_ic + ctrl[im.end(1):]

    return re.sub(r"<control [^>]*/>", _one, block), changed


#: The always-active admin control that hosts extra button keys (Search rides on
#: Pause here; turning a keycode button back "on" re-attaches its key to this).
_ADMIN_LED_KEYCODE_HOST = "UI_PAUSE"


def _add_admin_keycode_in_block(block: str, keycode: str) -> "tuple[str, int]":
    """Re-attach ``keycode`` to the group's host always-active control
    (:data:`_ADMIN_LED_KEYCODE_HOST`) so its physical button lights again —
    the inverse of :func:`_strip_admin_keycode_in_block`. Returns
    ``(new_block, controls_changed)``; 0 if there's no host control to attach to."""
    changed = 0

    def _one(cm):
        nonlocal changed
        ctrl = cm.group(0)
        if (f'name="{_ADMIN_LED_KEYCODE_HOST}"' not in ctrl
                or 'alwaysActive="1"' not in ctrl):
            return ctrl
        im = re.search(r'inputCodes="([^"]*)"', ctrl)
        if not im:
            return ctrl
        tokens = im.group(1).split("|")
        if keycode in tokens:
            return ctrl  # already attached
        tokens.append(keycode)
        changed += 1
        return ctrl[: im.start(1)] + "|".join(tokens) + ctrl[im.end(1):]

    # Only the first host control per group (there's one UI_PAUSE per group).
    return re.sub(r"<control [^>]*/>", _one, block, count=0), changed


@dataclass
class AdminLedControlState:
    """Current in-game state of one admin LED control, summarized across groups."""

    control: str                 # e.g. "UI_SELECT"
    friendly: str                # e.g. "select"
    always_active_count: int = 0  # groups where alwaysActive="1"
    inactive_count: int = 0       # groups where the control exists but isn't always-active
    colors: "dict[str, int]" = field(default_factory=dict)  # color name -> group count


@dataclass
class AdminLedPatchResult:
    """Outcome of :func:`set_admin_led_controls`."""

    dry_run: bool
    controls_xml_path: Optional[Path] = None
    active_changes: int = 0      # alwaysActive attributes flipped/added/removed
    color_changes: int = 0       # color attributes rewritten/added
    keycode_changes: int = 0     # keycodes_added + keycodes_removed
    keycodes_added: int = 0      # inputCodes tokens attached (search/mouse on, own key back)
    keycodes_removed: int = 0    # inputCodes tokens stripped (search/mouse off, own key off)
    groups_changed: int = 0      # control groups whose block was modified
    groups_added: int = 0        # new per-game control groups cloned in
    backup_path: Optional[Path] = None
    # friendly -> human summary of what was requested
    requested: "dict[str, str]" = field(default_factory=dict)
    # off-buttons that matched no lit control (already dark in-game)
    already_dark: "list[str]" = field(default_factory=list)
    # on-buttons with no host control to attach to (can't be lit on this cabinet)
    no_host: "list[str]" = field(default_factory=list)
    # buttons asked to light whose key is on no LEDBlinkyInputMap.xml port, so
    # LEDBlinky has no LED to light for them: friendly -> the key(s) it wants
    no_port: "dict[str, str]" = field(default_factory=dict)
    # admin controls added to groups that had none (``add_missing``)
    controls_added: int = 0


def _summarize_admin_led_text(text: str) -> "list[AdminLedControlState]":
    """Summarize the admin controls found in a chunk of controls-XML text."""
    states: "list[AdminLedControlState]" = []
    for friendly, control in ADMIN_LED_CONTROLS.items():
        st = AdminLedControlState(control=control, friendly=friendly)
        # Only <control ...> elements that carry an alwaysActive attribute are
        # per-group admin entries; the bare global definitions have neither
        # alwaysActive nor color and are skipped.
        for m in re.finditer(rf'<control\s+name="{re.escape(control)}"([^>]*)/>', text):
            attrs = m.group(1)
            am = re.search(r'\balwaysActive="([01])"', attrs)
            if am is None:
                continue
            if am.group(1) == "1":
                st.always_active_count += 1
            else:
                st.inactive_count += 1
            cm = re.search(r'\bcolor="([^"]*)"', attrs)
            if cm and cm.group(1):
                color = _xml_unescape(cm.group(1))
                st.colors[color] = st.colors.get(color, 0) + 1
        states.append(st)
    return states


def read_admin_led_state(
    config: Config, emulator: "Optional[str]" = None,
) -> "list[AdminLedControlState]":
    """Summarize the current in-game admin LED controls from LEDBlinkyControls.xml.

    Reports, per control, in how many control groups it is ``alwaysActive="1"``
    (lit in-game) vs present-but-inactive, and the distribution of its colors.
    Pass ``emulator`` to restrict the summary to one console's groups.
    """
    xml_path = _require_controls_xml(config)
    text = _read_editable_text(xml_path)
    if emulator:
        _pre, text, _post = _scoped_region(text, emulator)
    return _summarize_admin_led_text(text)


def read_admin_led_state_by_emulator(
    config: Config,
) -> "list[tuple[str, list[AdminLedControlState]]]":
    """Per-emulator admin LED summary: ``[(emuname, [states…]), …]`` in file
    order. Lets you see which consoles actually have the admin controls (and in
    what colors) versus which have none — the key check when a system's admin
    buttons aren't changing."""
    xml_path = _require_controls_xml(config)
    text = _read_editable_text(xml_path)
    out: "list[tuple[str, list[AdminLedControlState]]]" = []
    for m in re.finditer(r'<emulator emuname="([^"]+)"[^>]*>(.*?)</emulator>', text, re.S):
        out.append((_xml_unescape(m.group(1)), _summarize_admin_led_text(m.group(2))))
    return out


#: One <controlGroup>…</controlGroup> block (non-greedy).
_CONTROLGROUP_RE = re.compile(r"<controlGroup\b.*?</controlGroup>", re.S)

#: A control group's ``groupName`` (the game, or ``DEFAULT``).
_GROUP_NAME_RE = re.compile(r'<controlGroup\b[^>]*?\bgroupName="([^"]*)"')


def _xml_unescape(value: str) -> str:
    """An attribute value as text (``Game_&amp;_Watch`` -> ``Game_&_Watch``)."""
    return _xml_saxutils.unescape(value, {"&quot;": '"', "&apos;": "'"})


def _xml_attr(value: str) -> str:
    """Text made safe inside a double-quoted XML attribute."""
    return _xml_saxutils.escape(value, {'"': "&quot;"})


def game_group_name(game: str) -> str:
    """The ``groupName`` LEDBlinky looks up for a game: its name as the wheel
    lists it, with spaces as underscores (dots kept)."""
    return game.strip().replace(" ", "_")


def _emulator_in_text(text: str, system: str) -> "Optional[str]":
    """The ``emuname`` of the LEDBlinkyControls.xml section LEDBlinky uses for
    a HyperSpin wheel, or None when the file has none.

    LEDBlinky takes the wheel's name with spaces as underscores, cut at its
    last dot (``Tiger Game.com`` -> ``Tiger_Game``), and compares it without
    case; the uncut name is tried after that.  Returned in the file's
    spelling, as plain text, so it can be passed on as ``emulator``."""
    wanted = [wheel_section_name(system).lower(), system.strip().replace(" ", "_").lower()]
    names = [_xml_unescape(n) for n in re.findall(r'<emulator emuname="([^"]+)"', text)]
    for w in wanted:
        for n in names:
            if n.lower() == w:
                return n
    return None


def _require_controls_xml(config: Config) -> Path:
    xml_path = _controls_xml_path(config)
    if xml_path is None:
        raise ValueError(
            "ledblinky_dir not configured. Run: spindoctor config set ledblinky_dir <path>"
        )
    if not xml_path.exists():
        raise ValueError(f"LEDBlinkyControls.xml not found at {xml_path}")
    return xml_path


def list_admin_led_emulators(config: Config) -> "list[str]":
    """Return every ``emuname`` declared in LEDBlinkyControls.xml, sorted."""
    xml_path = _require_controls_xml(config)
    text = _read_editable_text(xml_path)
    return sorted({_xml_unescape(n) for n in re.findall(r'<emulator emuname="([^"]+)"', text)})


def wheel_emulator(config: Config, system: str) -> str:
    """The ``emuname`` a wheel's lights are under. Raises ValueError when it has none."""
    found = _emulator_in_text(_read_editable_text(_require_controls_xml(config)), system)
    if found is None:
        raise ValueError(f"{CONTROLS_XML_NAME} has no lights for {system} yet. Set them up first: "
                         "spindoctor ledblinky setup --all-steps --apply")
    return found


def _palette_names(config: Config) -> "list[str]":
    """Named colors from Color-RGB.ini (empty list if the file is absent)."""
    color_rgb_path = Path(config.ledblinky_dir) / COLOR_RGB_NAME
    if not color_rgb_path.exists():
        return []
    _, palette = parse_color_rgb_ini(color_rgb_path)
    return [e.name for e in palette]


def _validate_admin_colors(config: Config, names: "list[str]") -> None:
    """Raise ValueError if any name is not in Color-RGB.ini (when it exists)."""
    valid = set(_palette_names(config))
    if not valid:
        return  # no palette to validate against — same policy as other commands
    bad = [c for c in names if c not in valid]
    if bad:
        raise ValueError(
            f"Unknown color(s): {', '.join(repr(c) for c in bad)}. "
            f"Available: {', '.join(sorted(valid))}"
        )


def _scoped_region(text: str, emulator: "Optional[str]") -> "tuple[str, str, str]":
    """Split *text* into (before, region, after) where *region* is the body of
    the named ``<emulator>`` block, or the whole document when *emulator* is
    None. controlGroup edits are confined to *region*."""
    if not emulator:
        return "", text, ""
    plain = _xml_unescape(emulator)
    m = next((m for m in re.finditer(r'<emulator emuname="([^"]*)"[^>]*>(.*?)</emulator>', text, re.S)
              if _xml_unescape(m.group(1)) == plain), None)
    if not m:
        raise ValueError(
            f"Emulator {emulator!r} not found in LEDBlinkyControls.xml."
        )
    return text[: m.start(2)], m.group(2), text[m.end(2):]


def _transform_control_groups(text, emulator, fn, groups=None, cloned_groups=None):
    """Apply *fn(group_block) -> new_block* to every ``<controlGroup>`` in the
    scoped region. Returns ``(new_text, groups_changed)``. Global control
    definitions (outside any controlGroup) are never seen by *fn*.

    *groups*, when given, is a set of lower-case ``groupName`` values: only
    those groups are passed to *fn* (one game's group, not its whole wheel).
    *cloned_groups* is an optional mutable set of newly cloned group names:
    unchanged clones are removed from the text and set, preserving inheritance."""
    pre, region, post = _scoped_region(text, emulator)
    changed = 0

    def _one(m):
        nonlocal changed
        if groups is not None:
            gm = _GROUP_NAME_RE.match(m.group(0))
            if gm is None or _xml_unescape(gm.group(1)).lower() not in groups:
                return m.group(0)
        new = fn(m.group(0))
        if new != m.group(0):
            changed += 1
        elif cloned_groups:
            gm = _GROUP_NAME_RE.match(m.group(0))
            name = _xml_unescape(gm.group(1)).lower() if gm else None
            if name in cloned_groups:
                cloned_groups.remove(name)
                return ""
        return new

    region = _CONTROLGROUP_RE.sub(_one, region)
    return pre + region + post, changed


#: The keycode(s) each admin control uses to light its own physical button.
#: Turning a button "off" reliably means removing these from its ``inputCodes``
#: (confirmed on real hardware: ``alwaysActive="0"`` alone does NOT darken a
#: button — LedBlinky still shows the control's color while the button's key is
#: mapped; clearing the key is what makes it fall to ``defaultInactive`` = off).
#: Turning it back on re-adds them. Other (unrelated) tokens — e.g. Search's
#: KEYCODE_SLASH riding on UI_PAUSE — are preserved either way.
ADMIN_LED_OWN_KEYCODES: "dict[str, tuple[str, ...]]" = {
    "exit": ("KEYCODE_ESC",),
    "pause": ("KEYCODE_P", "KEY_MAMEPAUSE"),
    "select": ("KEYCODE_ENTER",),
}


def _recolor_admin_in_block(
    block: str, friendly: str, value: object,
) -> "tuple[str, int, int, int, int]":
    """Within one group block, set the state of one admin control.

    ``value`` is ``"off"`` or a color name.
      * off   → ``alwaysActive="0"`` **and** the control's own keycode(s) removed
                from ``inputCodes`` (the combination that actually darkens the
                button in-game; ``alwaysActive="0"`` alone does not).
      * color → ``alwaysActive="1"``, ``color="<name>"``, and the control's own
                keycode(s) restored if a previous "off" had stripped them.

    Returns ``(block, active_changes, color_changes, keys_added, keys_removed)``
    — ``active_changes`` counts alwaysActive flips only; the control's own
    keycodes put back or taken off are ``keys_added`` / ``keys_removed``. Only
    rewrites the control if it already exists in the block; unrelated keycode
    tokens are preserved."""
    control = ADMIN_LED_CONTROLS[friendly]
    if f'name="{control}"' not in block:
        return block, 0, 0, 0, 0
    turn_off = isinstance(value, str) and value.lower() == "off"
    own = ADMIN_LED_OWN_KEYCODES[friendly]
    counts = {"ac": 0, "cc": 0, "ka": 0, "kr": 0}

    def _rewrite(m):
        ctrl = m.group(0)
        # alwaysActive
        new_active = "0" if turn_off else "1"
        am = re.search(r'\balwaysActive="([01])"', ctrl)
        if am and am.group(1) != new_active:
            ctrl = ctrl[:am.start(1)] + new_active + ctrl[am.end(1):]
            counts["ac"] += 1
        # inputCodes: strip (off) or restore (on) this button's own keys
        im = re.search(r'\binputCodes="([^"]*)"', ctrl)
        if im:
            tokens = [t for t in im.group(1).split("|") if t]
            if turn_off:
                new_tokens = [t for t in tokens if t not in own]
            else:
                new_tokens = list(tokens) + [k for k in own if k not in tokens]
            if new_tokens != tokens:
                ctrl = ctrl[:im.start(1)] + "|".join(new_tokens) + ctrl[im.end(1):]
                if turn_off:
                    counts["kr"] += len(tokens) - len(new_tokens)
                else:
                    counts["ka"] += len(new_tokens) - len(tokens)
        # color (only when lighting)
        if not turn_off:
            cm = re.search(r'\bcolor="([^"]*)"', ctrl)
            if cm and _xml_unescape(cm.group(1)) != str(value):
                ctrl = ctrl[:cm.start(1)] + _xml_attr(str(value)) + ctrl[cm.end(1):]
                counts["cc"] += 1
        return ctrl

    # Rewrite only the first matching per-group control element.
    block = re.sub(rf'<control\s+name="{re.escape(control)}"[^>]*/>', _rewrite, block, count=1)
    return block, counts["ac"], counts["cc"], counts["ka"], counts["kr"]


def _set_admin_color_in_block(block: str, friendly: str, color: str) -> "tuple[str, int]":
    """Within one group block, change only the ``color=`` of one admin control.

    Unlike :func:`_recolor_admin_in_block` its ``alwaysActive`` and
    ``inputCodes`` are left as they are, so a button turned off stays dark.
    Returns ``(block, color_changes)``."""
    control = ADMIN_LED_CONTROLS[friendly]
    changed = 0

    def _rewrite(m):
        nonlocal changed
        ctrl = m.group(0)
        cm = re.search(r'\bcolor="([^"]*)"', ctrl)
        if cm is None or _xml_unescape(cm.group(1)) == color:
            return ctrl
        changed += 1
        return ctrl[:cm.start(1)] + _xml_attr(color) + ctrl[cm.end(1):]

    # Only the first matching per-group control element, as above.
    block = re.sub(rf'<control\s+name="{re.escape(control)}"[^>]*/>', _rewrite, block, count=1)
    return block, changed


def _write_xml(result: AdminLedPatchResult, xml_path: Path, text: str,
               config: Config, dry_run: bool, backup: bool, before: str) -> None:
    if dry_run or (result.active_changes == 0 and result.color_changes == 0
                   and result.keycode_changes == 0
                   and result.groups_changed == 0 and result.groups_added == 0):
        return
    if backup:
        result.backup_path = _backup(xml_path, _config_backup_dir(config), before=before)
    _write_windows_text(xml_path, text)


def set_admin_led_controls(
    config: Config,
    updates: "Optional[dict[str, object]]" = None,
    off_buttons: "Optional[list[str]]" = None,
    on_buttons: "Optional[list[str]]" = None,
    emulator: "Optional[str]" = None,
    dry_run: bool = True,
    backup: bool = True,
    games: "Optional[list[str]]" = None,
    add_missing: bool = False,
) -> AdminLedPatchResult:
    """Set the in-game admin LED controls uniformly across control groups.

    ``updates`` maps a friendly name (``exit``/``pause``/``select``) to either
    the string ``"off"`` (set ``alwaysActive="0"`` — dark in-game) or a color
    name (set ``alwaysActive="1"`` and ``color="<name>"`` — lit in that color).

    ``off_buttons`` is a list of *keycode-driven* admin buttons
    (``search``/``lmouse``/``rmouse``) to blank in-game. These aren't their own
    LED control — their send-key rides on another always-active control's
    ``inputCodes`` — so "off" removes just that keycode token, leaving the other
    buttons on that control (e.g. Pause) lit. A button whose keycode isn't found
    on any lit control is reported in ``result.already_dark``.

    Every group gets the same treatment (the "uniform" mode). Pass ``emulator``
    to restrict to one emulator's groups, and ``games`` (with ``emulator``) to
    restrict it to those games: a game with no group of its own first gets a
    copy of the emulator's ``DEFAULT`` group, so only that game changes.
    Only elements already present are rewritten unless ``add_missing`` is
    set, which adds a lit Exit / Pause / Select control (with its own key) to
    groups in scope that have none; LedBlinky's bare global control
    definitions are left untouched. Colors are validated against
    ``Color-RGB.ini`` when it is present.

    A button asked to light whose key no ``LEDBlinkyInputMap.xml`` port lists
    can't light at all (LEDBlinky lights the port that lists a control's key);
    it is reported in ``result.no_port``.
    """
    updates = dict(updates or {})
    off_buttons = list(off_buttons or [])
    on_buttons = list(on_buttons or [])
    games = [g for g in (games or []) if g.strip()]
    result = AdminLedPatchResult(dry_run=dry_run)
    xml_path = _require_controls_xml(config)
    result.controls_xml_path = xml_path
    if not updates and not off_buttons and not on_buttons:
        raise ValueError("No admin LED updates requested.")
    if games and not emulator:
        raise ValueError("--game requires --system or --emulator (a game's group is in its wheel's section).")

    unknown = [k for k in updates if k not in ADMIN_LED_CONTROLS]
    if unknown:
        raise ValueError(
            f"Unknown admin button(s): {', '.join(unknown)}. "
            f"Choose from: {', '.join(ADMIN_LED_CONTROLS)}."
        )
    bad_key = [b for b in (off_buttons + on_buttons) if b not in ADMIN_LED_KEYCODES]
    if bad_key:
        raise ValueError(
            f"Unknown button(s): {', '.join(bad_key)}. "
            f"Choose from: {', '.join(ADMIN_LED_KEYCODES)}."
        )
    both = set(off_buttons) & set(on_buttons)
    if both:
        raise ValueError(f"Can't turn {', '.join(sorted(both))} both on and off.")
    if on_buttons and str(updates.get("pause", "")).lower() == "off":
        raise ValueError(
            f"Can't turn pause off and {', '.join(on_buttons)} on: that button lights through Pause's control, "
            "so it needs Pause lit. Nothing was changed."
        )
    _validate_admin_colors(
        config, [v for v in updates.values() if isinstance(v, str) and v.lower() != "off"]
    )
    for friendly, value in updates.items():
        result.requested[friendly] = "off" if (
            isinstance(value, str) and value.lower() == "off"
        ) else f"{value} (lit)"
    for b in off_buttons:
        result.requested[b] = "off"
    for b in on_buttons:
        result.requested[b] = "on"

    lit = {f: v for f, v in updates.items() if not (isinstance(v, str) and v.lower() == "off")}
    port_codes = _input_map_codes(config)
    if port_codes is not None:
        wanted = [(f, ADMIN_LED_OWN_KEYCODES[f]) for f in lit]
        wanted += [(b, (ADMIN_LED_KEYCODES[b],)) for b in on_buttons]
        for friendly, keys in wanted:
            if not any(k.upper() in port_codes for k in keys):
                result.no_port[friendly] = " or ".join(keys)

    text = _read_editable_text(xml_path)
    only_groups = None
    cloned_groups = set()
    if games:
        text, only_groups, cloned_groups = _only_these_games(config, text, emulator, games)
    matched_off: "set[str]" = set()
    matched_on: "set[str]" = set()

    def _fn(block):
        if add_missing and lit:
            missing = {f: str(v) for f, v in lit.items()
                       if f'name="{ADMIN_LED_CONTROLS[f]}"' not in block}
            if missing:
                block = _insert_admin_controls(block, missing)
                result.controls_added += len(missing)
                result.active_changes += len(missing)
                result.color_changes += len(missing)
        for friendly, value in updates.items():
            block, ac, cc, ka, kr = _recolor_admin_in_block(block, friendly, value)
            result.active_changes += ac
            result.color_changes += cc
            result.keycodes_added += ka
            result.keycodes_removed += kr
            result.keycode_changes += ka + kr
        for b in off_buttons:
            block, kc = _strip_admin_keycode_in_block(block, ADMIN_LED_KEYCODES[b])
            if kc:
                matched_off.add(b)
                result.keycodes_removed += kc
                result.keycode_changes += kc
        for b in on_buttons:
            block, kc = _add_admin_keycode_in_block(block, ADMIN_LED_KEYCODES[b])
            if kc:
                matched_on.add(b)
                result.keycodes_added += kc
                result.keycode_changes += kc
        return block

    text, result.groups_changed = _transform_control_groups(
        text, emulator, _fn, groups=only_groups, cloned_groups=cloned_groups)
    result.groups_added = len(cloned_groups)
    result.already_dark = [b for b in off_buttons if b not in matched_off]
    # on-buttons that found no host control to attach to (can't be lit here)
    result.no_host = [b for b in on_buttons if b not in matched_on]
    _write_xml(result, xml_path, text, config, dry_run, backup,
               f"Exit, Pause, and Select ({_scope_text(emulator, games)})")
    return result


def _input_map_codes(config: Config) -> "Optional[set[str]]":
    """Every input code a ``LEDBlinkyInputMap.xml`` port lists (upper case),
    or None when the file is absent or unreadable.  LEDBlinky lights the port
    that lists one of a control's ``inputCodes``; a key on no port lights
    nothing."""
    if not config.ledblinky_dir:
        return None
    path = Path(config.ledblinky_dir) / "LEDBlinkyInputMap.xml"
    try:
        text = _read_editable_text(path)
    except (OSError, ValueError):
        return None
    codes: "set[str]" = set()
    for m in re.finditer(r'<port\b[^>]*?\binputCodes="([^"]*)"', text):
        codes.update(t.strip().upper() for t in m.group(1).split("|") if t.strip())
    return codes


def _insert_admin_controls(block: str, colors: "dict[str, str]") -> str:
    """Add lit Exit / Pause / Select controls (friendly -> color) to one
    group's player-0 block, making the block first if the group has none."""
    nl = "\r\n" if "\r\n" in block else "\n"
    lines = "".join(
        f'{nl}        <control name="{ADMIN_LED_CONTROLS[f]}" voice="" '
        f'alwaysActive="1" color="{_xml_attr(c)}" '
        f'inputCodes="{_ADMIN_LED_INPUTCODES[f]}" />'
        for f, c in colors.items()
    )
    pm = re.search(r'(<player number="0">)(.*?)(</player>)', block, re.S)
    if pm:
        # Insert before the closing </player> of the player-0 block.
        return block[: pm.start(3)] + lines + nl + "      " + block[pm.start(3):]
    pm = re.search(r'<player number="0"\s*/>', block)
    if pm:
        return (block[: pm.start()] + f'<player number="0">{lines}{nl}      </player>'
                + block[pm.end():])
    # No player-0 block — create one right after the <controlGroup …> tag.
    gm = re.match(r'(<controlGroup\b[^>]*>)', block)
    player0 = f'{nl}      <player number="0">{lines}{nl}      </player>'
    return block[: gm.end(1)] + player0 + block[gm.end(1):]


def is_mame_named(system: str) -> bool:
    """Whether LEDBlinky treats a wheel's name as MAME."""
    return "MAME" in system.upper()


def is_mame_section(emulator: str) -> bool:
    """LEDBlinky treats an emulator with ``MAME`` in its name as MAME: a
    game's buttons come from Controls.ini and MAME's own keys, and a game's
    group in LEDBlinkyControls.xml lists the controls it lights."""
    return is_mame_named(_xml_unescape(emulator))


#: Primary controls LEDBlinky switches an Ultimarc ServoStik to 4-way for; it
#: switches every other game to 8-way (its readme: "4-way mode for 2-way and
#: 4-way games, all other games will switch to 8-way").
SERVOSTIK_4WAY_CONTROLS = frozenset({"CONTROL_JOY4WAY", "CONTROL_JOY2WAY"})

_EMULATOR_BLOCK_RE = re.compile(r'<emulator\b[^>]*\bemuname="([^"]*)"[^>]*>(.*?)</emulator>', re.S)
_PRIMARY_CONTROL_RE = re.compile(r'<control\b[^>]*\bprimaryControl="1"[^>]*>')
_CONTROL_NAME_RE = re.compile(r'\bname="([^"]*)"')


def servostik_four_way_games(config: Config, systems: Iterable[str]) -> "dict[str, list[str]]":
    """Per wheel, the games LEDBlinky switches a ServoStik to 4-way for.

    With ``[JDR] UseServoStik=1`` LEDBlinky switches the stick at game start
    from the game's primary control: 4-way for a 2-way or 4-way joystick, 8-way
    for anything else, including a game it has no data for.  The primary
    control is the ``primaryControl="1"`` control of the game's group in the
    wheel's ``LEDBlinkyControls.xml`` section (looked up as
    :func:`_emulator_in_text` does).  On a wheel LEDBlinky treats as MAME, a
    game with no group there is looked up in ``controls.ini`` (controls.dat
    ``P1Controls``, e.g. ``joy4way``); MAME's own XML, which LEDBlinky falls
    back to after that, isn't read.  ``DEFAULT`` groups don't count.
    Read-only; a wheel with no such game maps to an empty list.
    """
    from .ledblinky_profiles import community_joystick, read_ini_sections

    wanted = list(systems)
    out: dict[str, list[str]] = {s: [] for s in wanted}
    if not config.ledblinky_dir:
        return out
    base = Path(config.ledblinky_dir)
    xml = base / CONTROLS_XML_NAME
    try:
        text = _read_editable_text(xml) if xml.is_file() else ""
    except OSError:
        text = ""
    # lower-cased emuname -> {groupName: its primary control, upper-cased, or ""}
    sections: dict[str, dict[str, str]] = {}
    for m in _EMULATOR_BLOCK_RE.finditer(text):
        groups = sections.setdefault(_xml_unescape(m.group(1)).lower(), {})
        for block in _CONTROLGROUP_RE.findall(m.group(2)):
            gm = _GROUP_NAME_RE.search(block)
            if gm is None:
                continue
            primary = ""
            tag = _PRIMARY_CONTROL_RE.search(block)
            if tag is not None:
                nm = _CONTROL_NAME_RE.search(tag.group(0))
                primary = nm.group(1).upper() if nm else ""
            groups.setdefault(_xml_unescape(gm.group(1)), primary)
    controls: Optional[dict[str, dict[str, str]]] = None
    for system in wanted:
        groups = (sections.get(wheel_section_name(system).lower())
                  or sections.get(system.strip().replace(" ", "_").lower()) or {})
        found = [g for g, primary in groups.items()
                 if g.upper() != "DEFAULT" and primary in SERVOSTIK_4WAY_CONTROLS]
        if is_mame_named(system):
            if controls is None:
                controls = read_ini_sections(ledblinky_file(base, CONTROLS_INI_NAME))
            have = {g.lower() for g in groups}
            for game in _wheel_game_names(config, system) or []:
                entry = controls.get(game.lower())
                if game.lower() not in have and entry and community_joystick(entry):
                    found.append(game)
        out[system] = found
    return out


def _ensure_game_groups(
    region: str, games: "list[str]", clone: bool = True,
) -> "tuple[str, dict[str, str], list[str]]":
    """Within one emulator's body *region*, make sure each game in *games* has
    its own control group, cloning the emulator's ``DEFAULT`` group (renamed)
    for a game that has none.

    A game's group is named the way LEDBlinky looks it up
    (:func:`game_group_name`: spaces as underscores) and an existing group is
    matched without case.  Returns ``(new_region, {game: groupName as written},
    cloned_games)``.  Cloning DEFAULT means the game inherits DEFAULT's
    controls verbatim, so it lights exactly as before until its colors change.
    With ``clone=False`` nothing is added and a game with no group is left
    out of the mapping.  Raises ValueError if a game needs a group and there's
    no DEFAULT to clone.
    """
    existing = {
        _xml_unescape(n).lower(): n
        for n in re.findall(r'<controlGroup\b[^>]*?\bgroupName="([^"]*)"', region)
    }
    names: "dict[str, str]" = {}
    todo: "list[tuple[str, str]]" = []
    for game in games:
        gname = game_group_name(game)
        hit = existing.get(gname.lower())
        if hit is None:
            if not clone:
                continue
            hit = _xml_attr(gname)
            existing[gname.lower()] = hit
            todo.append((game, hit))
        names[game] = hit
    if not todo:
        return region, names, []
    dm = re.search(r'<controlGroup\b[^>]*?\bgroupName="DEFAULT".*?</controlGroup>', region, re.S)
    if dm is None:
        raise ValueError(
            "Cannot create per-game groups: this emulator has no DEFAULT "
            "control group to clone."
        )
    default_block = dm.group(0)
    nl = "\r\n" if "\r\n" in default_block else "\n"
    additions = ""
    for game, attr in todo:
        voice = _xml_attr(game.strip())
        clone = re.sub(r'(\bgroupName=")DEFAULT(")', lambda m: m.group(1) + attr + m.group(2),
                       default_block, count=1)
        # Update the voice/description attr to the game name if present.
        clone = re.sub(r'(<controlGroup\b[^>]*?\bvoice=")[^"]*(")',
                       lambda m: m.group(1) + voice + m.group(2), clone, count=1)
        additions += nl + "    " + clone
    region = region[: dm.end()] + additions + region[dm.end():]
    return region, names, [g for g, _a in todo]


def _refuse_games_not_on_wheel(config: Config, text: str, emulator: str, games: "list[str]") -> None:
    """Raise ValueError when a game in *games* is neither on a wheel that uses
    the *emulator* section nor in that section already: LEDBlinky never looks
    its group up, so it would be junk.  Without the database of every such
    wheel there is no telling, so any name is taken."""
    from .config import get_systems

    _pre, region, _post = _scoped_region(text, emulator)
    known = {_xml_unescape(n).lower() for n in re.findall(r'<controlGroup\b[^>]*?\bgroupName="([^"]*)"', region)}
    section = f'<emulator emuname="{_xml_attr(_xml_unescape(emulator))}"'
    wheels = [_wheel_game_names(config, s) for s in get_systems(config) if _emulator_in_text(section, s)]
    if not wheels or None in wheels:
        return
    known.update(game_group_name(g).lower() for names in wheels for g in names)
    missing = [g for g in games if game_group_name(g).lower() not in known]
    if missing:
        raise ValueError(
            f"{' and '.join(missing)} isn't on the {_xml_unescape(emulator)} wheel, so nothing was changed. "
            "Use the game's name as the wheel's database lists it."
        )


def _only_these_games(
    config: Config, text: str, emulator: str, games: "list[str]",
) -> "tuple[str, set[str], set[str]]":
    """Make ready to change *games* alone: ``(text, their groups, the groups added for them)``.

    Group names are in lower case. Raises ValueError for a game that isn't on
    the wheel, and for a MAME game with no group of its own."""
    _refuse_games_not_on_wheel(config, text, emulator, games)
    pre, region, post = _scoped_region(text, emulator)
    region, names, cloned = _ensure_game_groups(region, games, clone=not is_mame_section(emulator))
    missing = [g for g in games if g not in names]
    if missing:
        # A MAME game's group lists the buttons it lights; a copy of
        # DEFAULT would light DEFAULT's buttons instead of the game's.
        raise ValueError(
            f"{', '.join(missing)}: no group of its own in the {emulator} section. "
            "MAME games light the buttons Controls.ini lists, and a copy of "
            "DEFAULT would light DEFAULT's instead, so it can't be changed alone."
        )
    return (pre + region + post, {_xml_unescape(n).lower() for n in names.values()},
            {_xml_unescape(names[g]).lower() for g in cloned})


def randomize_admin_led_controls(
    config: Config,
    buttons: "Optional[list[str]]" = None,
    seed: int = 0,
    emulator: "Optional[str]" = None,
    games: "Optional[list[str]]" = None,
    dry_run: bool = True,
    backup: bool = True,
) -> AdminLedPatchResult:
    """Give each control GROUP a random admin color per button.

    For every control group (in scope) that already has the admin controls,
    each requested button is recolored to a random pick from ``Color-RGB.ini``.
    Deterministic given ``seed``. Note: games without their own control group
    share their emulator's DEFAULT group, so they all get that group's colors —
    per-*game* variety only appears for games that have their own group.

    Pass ``games`` (with ``emulator``) to recolor only those games: each named
    ROM first gets its own control group cloned from the emulator's DEFAULT (if
    it doesn't have one already), so it then draws its own random colors, and
    every other group stays as it is.  A MAME game with no group is refused, as
    :func:`set_admin_led_controls` does: the copy would light DEFAULT's buttons.

    ``buttons`` defaults to all of ``exit``/``pause``/``select``. Active state
    (alwaysActive) and keys are left unchanged; only ``color=`` is randomized,
    so a button turned off with :func:`set_admin_led_controls` stays dark.
    """
    import random

    result = AdminLedPatchResult(dry_run=dry_run)
    xml_path = _require_controls_xml(config)
    result.controls_xml_path = xml_path

    buttons = list(buttons) if buttons else list(ADMIN_LED_CONTROLS)
    unknown = [b for b in buttons if b not in ADMIN_LED_CONTROLS]
    if unknown:
        raise ValueError(
            f"Unknown admin button(s): {', '.join(unknown)}. "
            f"Choose from: {', '.join(ADMIN_LED_CONTROLS)}."
        )
    if games and not emulator:
        raise ValueError("--games requires --emulator (DEFAULT groups are per-emulator).")
    is_dark = _dark_color_test(config)
    palette = [c for c in _palette_names(config) if not is_dark(c)]
    if not palette:
        raise ValueError(
            "No usable colors found in Color-RGB.ini to randomize from."
        )
    result.requested = {b: "random" for b in buttons}
    rng = random.Random(seed)
    text = _read_editable_text(xml_path)

    # Optionally clone DEFAULT into a dedicated group per named game first, so
    # each ends up with its own (independently-randomized) control group.
    only_groups = None
    if games:
        text, only_groups, cloned = _only_these_games(config, text, emulator, games)
        result.groups_added = len(cloned)

    def _fn(block):
        # Deterministic per-group: draw a fresh color per requested button that
        # exists in this group.
        for friendly in buttons:
            control = ADMIN_LED_CONTROLS[friendly]
            if f'name="{control}"' not in block:
                continue
            block, cc = _set_admin_color_in_block(block, friendly, rng.choice(palette))
            result.color_changes += cc
        return block

    text, result.groups_changed = _transform_control_groups(text, emulator, _fn, groups=only_groups)
    _write_xml(result, xml_path, text, config, dry_run, backup,
               f"Random Exit, Pause, and Select ({_scope_text(emulator, games or ())})")
    return result


#: Default colors used when *adding* the admin controls to a group.
ADMIN_LED_ADD_DEFAULTS: "dict[str, str]" = {
    "exit": "Red", "pause": "Yellow", "select": "Green",
}

#: MAME input codes written on newly-added admin controls (matches the DEFAULT
#: group's own entries).
_ADMIN_LED_INPUTCODES: "dict[str, str]" = {
    "exit": "KEYCODE_ESC",
    "pause": "KEYCODE_P|KEY_MAMEPAUSE",
    "select": "KEYCODE_ENTER",
}


def add_admin_led_controls(
    config: Config,
    emulator: "Optional[str]" = None,
    colors: "Optional[dict[str, str]]" = None,
    dry_run: bool = True,
    backup: bool = True,
) -> AdminLedPatchResult:
    """Add the always-active admin LED controls (Exit/Pause/Select) to control
    groups that lack them — e.g. to make the admin buttons light in-game on a
    console (emulator) that has none. Existing admin controls are left as-is
    (use :func:`set_admin_led_controls` to recolor those). Pass ``emulator`` to
    target one console; omit it to cover every emulator.
    """
    result = AdminLedPatchResult(dry_run=dry_run)
    xml_path = _require_controls_xml(config)
    result.controls_xml_path = xml_path

    colors = dict(ADMIN_LED_ADD_DEFAULTS, **(colors or {}))
    _validate_admin_colors(config, list(colors.values()))
    result.requested = {f: f"{colors[f]} (add)" for f in ADMIN_LED_CONTROLS}
    text = _read_editable_text(xml_path)

    def _fn(block):
        missing = [f for f, c in ADMIN_LED_CONTROLS.items() if f'name="{c}"' not in block]
        if not missing:
            return block
        result.active_changes += len(missing)
        result.color_changes += len(missing)
        return _insert_admin_controls(block, {f: colors[f] for f in missing})

    text, result.groups_changed = _transform_control_groups(text, emulator, _fn)
    _write_xml(result, xml_path, text, config, dry_run, backup,
               f"Add Exit, Pause, and Select ({_scope_text(emulator)})")
    return result


def remove_admin_led_controls(
    config: Config,
    emulator: "Optional[str]" = None,
    dry_run: bool = True,
    backup: bool = True,
) -> AdminLedPatchResult:
    """Remove the admin LED controls (Exit/Pause/Select) from control groups —
    the inverse of :func:`add_admin_led_controls`. Those buttons then fall back
    to the group's ``defaultInactive`` color (off) during gameplay. Pass
    ``emulator`` to target one console; omit it to cover every emulator."""
    result = AdminLedPatchResult(dry_run=dry_run)
    xml_path = _require_controls_xml(config)
    result.controls_xml_path = xml_path
    result.requested = {f: "removed" for f in ADMIN_LED_CONTROLS}
    text = _read_editable_text(xml_path)

    def _fn(block):
        for control in ADMIN_LED_CONTROLS.values():
            # Drop the whole line (leading whitespace + the self-closing tag)
            # only for entries that carry alwaysActive (the per-group admin
            # controls), never the bare global definitions.
            new = re.sub(
                rf'[ \t]*<control\s+name="{re.escape(control)}"[^>]*?\balwaysActive="[01]"[^>]*/>\r?\n?',
                "", block,
            )
            if new != block:
                result.active_changes += 1
            block = new
        return block

    text, result.groups_changed = _transform_control_groups(text, emulator, _fn)
    _write_xml(result, xml_path, text, config, dry_run, backup,
               f"Remove Exit, Pause, and Select ({_scope_text(emulator)})")
    return result


def patch_admin_button_colors(
    config: Config,
    button_colors: "list[str]",
    admin_player: int = 3,
    dry_run: bool = True,
    backup: bool = True,
) -> AdminButtonPatchResult:
    """Set individual admin/cabinet button colors globally in ``Colors.ini``.

    Unlike :func:`fill_default_colors` which only touches ROMs with no
    existing entry, this function walks **every** section in ``Colors.ini``
    and updates (or inserts) ``P{admin_player}_BUTTON{i}`` keys so that the
    cabinet-level buttons always display the configured colors regardless of
    which game is running.

    With ``admin_player=3`` and ``button_colors=["Red","Blue","Green","White","White","Yellow"]``
    every ROM section gets::

        P3_BUTTON1=Red
        P3_BUTTON2=Blue
        P3_BUTTON3=Green
        P3_BUTTON4=White
        P3_BUTTON5=White
        P3_BUTTON6=Yellow

    Parameters
    ----------
    button_colors:
        Ordered list of color names — one per cabinet button.  The length of
        the list determines how many button keys are written.  All names are
        validated against the ``Color-RGB.ini`` palette.
    admin_player:
        Player slot used for the admin/cabinet buttons (default ``3``).
        For a 2-player cabinet the admin buttons typically use ``P3``.
        For a 1-player cabinet use ``2``.
    dry_run:
        When ``True`` (default) no files are written.
    backup:
        When ``True`` (default) a timestamped backup of ``Colors.ini`` is
        created before writing.

    Raises
    ------
    ValueError
        If ``ledblinky_dir`` is not configured, ``Colors.ini`` is absent,
        ``button_colors`` is empty, or a color name is not in the palette.
    """
    result = AdminButtonPatchResult(
        dry_run=dry_run,
        admin_player=admin_player,
        button_colors=list(button_colors),
    )

    if not config.ledblinky_dir:
        raise ValueError(
            "ledblinky_dir not configured. "
            "Run: spindoctor config set ledblinky_dir <path>"
        )
    if not button_colors:
        raise ValueError("button_colors must not be empty.")

    colors_ini_path = ledblinky_file(config.ledblinky_dir, COLORS_INI_NAME)
    if not colors_ini_path.exists():
        raise ValueError(f"Colors.ini not found at {colors_ini_path}")
    result.colors_ini_path = colors_ini_path

    # Validate color names against Color-RGB.ini palette
    color_rgb_path = Path(config.ledblinky_dir) / COLOR_RGB_NAME
    if color_rgb_path.exists():
        _, palette = parse_color_rgb_ini(color_rgb_path)
        valid_names = {e.name for e in palette}
        bad = [c for c in button_colors if c not in valid_names]
        if bad:
            raise ValueError(
                f"Unknown color(s): {', '.join(repr(c) for c in bad)}. "
                f"Available: {', '.join(sorted(valid_names))}"
            )

    existing_text = _read_editable_text(colors_ini_path)
    new_text, updated_names = _patch_admin_buttons_in_text(
        existing_text, admin_player, list(button_colors)
    )
    result.sections_updated = len(updated_names)
    result.updated_section_names = updated_names

    if not dry_run and result.sections_updated > 0:
        if backup:
            result.backup_path = _backup(colors_ini_path, _config_backup_dir(config), before="Admin button colors")
        _write_windows_text(colors_ini_path, new_text)

    return result


# ─── Colors.ini per-entry color randomization ────────────────────────────────


@dataclass
class RandomizeColorsResult:
    """Return value from :func:`randomize_entry_colors`."""

    dry_run: bool
    colors_ini_path: Optional[Path] = None
    sections_updated: int = 0        # sections with lit buttons, which were recolored
    sections_skipped: int = 0        # sections with no lit button (empty/unknown/all dark)
    sections_skipped_old_format: int = 0  # sections using ledcolor1=/joystick= hex format
    backup_path: Optional[Path] = None
    seed: Optional[int] = None
    palette_size: int = 0        # number of non-black colors available to draw from
    kept_dark: int = 0           # keys left alone because they are dark on purpose
    wheels: "dict[str, int]" = field(default_factory=dict)  # wheel -> its games that were recolored
    # Per-section detail for --verbose output: (section_name, button_colors, coin_start_colors)
    updated_details: "list[tuple[str, str, str]]" = field(default_factory=list)
    # With a wheel, games or every wheel, LEDBlinkyControls.xml changes too.
    system: Optional[str] = None
    games: "list[str]" = field(default_factory=list)
    controls_xml_path: Optional[Path] = None
    emulator: Optional[str] = None          # the wheel's section there (None: no section)
    xml_groups_changed: int = 0
    xml_groups_added: int = 0               # a game's own group, copied from DEFAULT
    xml_backup_path: Optional[Path] = None
    wheels_changed: int = 0
    games_changed: int = 0                  # 0 with *games* given

    @property
    def changes(self) -> int:
        return self.sections_updated + self.xml_groups_changed


#: Matches P{n}_COIN or P{n}_START keys — the "meta" button family.
_RAND_COIN_START_KEY_RE = re.compile(
    r"^\s*P\d+_(?:COIN|START)\s*=",
    re.IGNORECASE,
)

#: The same family's controls in LEDBlinkyControls.xml.
_RAND_COIN_START_CONTROL_RE = re.compile(r"P\d+_(?:COIN|START)", re.IGNORECASE)


def _pick_for(old: str, family: "dict[str, str]", palette: "list[str]", rng: "_random.Random",
              seeded: bool) -> str:
    """The random color that replaces *old* in this game: the same for the same
    color, and a different one for each while the palette has enough. It is never
    *old* itself, except with a seed, which gives the same colors whatever they were."""
    old = old.lower()
    if old not in family:
        unused = [c for c in palette if c not in family.values() and (seeded or c.lower() != old)]
        family[old] = rng.choice(unused or palette)
    return family[old]


def _randomize_group_block(block: str, palette: "list[str]", is_dark, rng: "_random.Random",
                           result: RandomizeColorsResult) -> str:
    """Random colors for one ``<controlGroup>``'s lit buttons, as Colors.ini's
    sections get them. Exit, Pause, and Select keep theirs."""
    buttons: "dict[str, str]" = {}
    coin_start: "dict[str, str]" = {}

    def _one(m):
        ctrl = m.group(0)
        name, color = (re.search(rf'\b{key}="([^"]*)"', ctrl) for key in ("name", "color"))
        if color is None or not color.group(1).strip() or (name and name.group(1) in _ADMIN_CONTROL_NAMES):
            return ctrl
        old = _xml_unescape(color.group(1))
        if is_dark(old):
            result.kept_dark += 1
            return ctrl
        family = coin_start if name and _RAND_COIN_START_CONTROL_RE.fullmatch(name.group(1)) else buttons
        return ctrl[:color.start(1)] + _xml_attr(_pick_for(old, family, palette, rng, result.seed is not None)) + ctrl[color.end(1):]

    return re.sub(r"<control\b[^>]*/>", _one, block)


def randomize_entry_colors(
    config: Config,
    dry_run: bool = True,
    backup: bool = True,
    seed: Optional[int] = None,
    system: Optional[str] = None,
    games: "Optional[list[str]]" = None,
    every_wheel: bool = False,
) -> RandomizeColorsResult:
    """Assign a random color to each game section's existing button keys.

    For **every** section in ``Colors.ini`` that contains at least one lit
    player button:

    * Each color its ``P*_BUTTON*`` and ``P*_JOYSTICK`` keys have now is
      replaced by one random color from ``Color-RGB.ini``, a different one for
      each — so buttons that matched still match, for every player slot, and
      buttons that differed still differ (while the palette has enough colors).
    * The ``P*_COIN`` and ``P*_START`` keys get draws of their own (which may
      happen to match a button color by chance).
    * Each game gets its own independent draws, so the cabinet looks varied.
    * Only **existing** keys are updated, and a button that is dark on purpose
      (``Black``, all zeros or blank) stays dark.
    * Colors that show as off are excluded from the draw.

    Pass *seed* to make the run reproducible — the same *seed* on the same
    ``Colors.ini`` always produces the same per-game color assignments.

    Parameters
    ----------
    seed:
        Optional integer seed for the PRNG.  ``None`` (default) uses system
        entropy so each run produces a fresh shuffle.
    system, games:
        Only this wheel, or only these games on it, in ``Colors.ini`` (MAME
        ROMs) and ``LEDBlinkyControls.xml`` (every other wheel).  A game with
        no group of its own there first gets a copy of the wheel's DEFAULT,
        except in a MAME section, as :func:`unify_colors` does.  On a whole
        wheel, games with no group of their own share DEFAULT's new colors.
        The in-game Exit, Pause, and Select keep their colors.
    every_wheel:
        Every wheel, in both files.  With none of the three, only
        ``Colors.ini`` changes.
    """
    games = [g.strip() for g in (games or []) if g.strip()]
    result = RandomizeColorsResult(dry_run=dry_run, seed=seed, system=system, games=games)
    if games and not system:
        raise ValueError("--game needs --system (the wheel the game is on).")

    if not config.ledblinky_dir:
        raise ValueError(
            "ledblinky_dir not configured. "
            "Run: spindoctor config set ledblinky_dir <path>"
        )

    colors_ini_path = ledblinky_file(config.ledblinky_dir, COLORS_INI_NAME)
    result.colors_ini_path = colors_ini_path
    xml_path = Path(config.ledblinky_dir) / CONTROLS_XML_NAME
    with_xml = bool(system or every_wheel) and xml_path.exists()
    if not colors_ini_path.exists() and not with_xml:
        raise ValueError(f"Colors.ini not found at {colors_ini_path}")
    wheel_games = _listed_games(config, system, games)

    # Build the palette of non-black named colors from Color-RGB.ini
    color_rgb_path = Path(config.ledblinky_dir) / COLOR_RGB_NAME
    if not color_rgb_path.exists():
        raise ValueError(
            f"{COLOR_RGB_NAME} not found at {color_rgb_path}. "
            "The palette file is required to build the random color pool."
        )
    _, palette = parse_color_rgb_ini(color_rgb_path)
    is_dark = _dark_color_test(config)
    non_black = [e.name for e in palette if not is_dark(e.name)]
    if not non_black:
        raise ValueError(
            "Color-RGB.ini contains no non-black colors to draw from. "
            "Add at least one color with non-zero R, G, or B."
        )
    result.palette_size = len(non_black)

    # Seed the PRNG — None means system entropy (different every run)
    rng = _random.Random(seed)

    # Parse Colors.ini into (name, header, body) sections
    existing_text = _read_editable_text(colors_ini_path) if colors_ini_path.exists() else ""
    sections = _split_ini_by_sections(existing_text)
    wanted = {g.lower() for g in games or wheel_games or []} if system else None

    # Pre-compile the regex for old-format keys so we can classify skips.
    _OLD_FORMAT_RE = re.compile(
        r"^(ledcolor\d+|joystick|start|coin)\s*=",
        re.IGNORECASE,
    )

    parts: "list[str]" = []
    sections_updated = 0
    sections_skipped = 0
    sections_skipped_old_format = 0
    updated_details: "list[tuple[str, str, str]]" = []

    for section_name, header_line, body_lines in sections:
        if section_name is None:
            # Preamble before the first [header] — preserve verbatim
            parts.extend(body_lines)
            continue

        assert header_line is not None
        parts.append(header_line)
        if wanted is not None and section_name.lower() not in wanted:
            parts.extend(body_lines)
            continue

        # The color each old color becomes, per family of buttons.
        buttons: "dict[str, str]" = {}
        coin_start: "dict[str, str]" = {}
        for line in body_lines:
            content = line.rstrip("\r\n")
            m = _PLAYER_KEY_LINE_RE.match(content)
            if m is None or not m.group(2) or is_dark(m.group(2)):
                if m is not None and m.group(2):
                    result.kept_dark += 1
                parts.append(line)
                continue
            family = coin_start if _RAND_COIN_START_KEY_RE.match(content) else buttons
            parts.append(m.group(1) + _pick_for(m.group(2), family, non_black, rng, seed is not None)
                         + m.group(3) + line[len(content):])

        if buttons or coin_start:
            sections_updated += 1
            updated_details.append((section_name, ", ".join(buttons.values()), ", ".join(coin_start.values())))
        else:
            # Classify the skip: old hex-format keys vs genuinely empty section.
            is_old_format = any(
                _OLD_FORMAT_RE.match(line.strip())
                for line in body_lines
                if line.strip()
            )
            if is_old_format:
                sections_skipped_old_format += 1
            else:
                sections_skipped += 1

    result.sections_updated = sections_updated
    result.sections_skipped = sections_skipped
    result.sections_skipped_old_format = sections_skipped_old_format
    result.updated_details = updated_details
    updated = {name.lower() for name, _b, _c in updated_details}
    result.wheels = _mame_wheels_listing(config, updated)

    before = after = ""
    if with_xml:
        result.controls_xml_path = xml_path
        before = after = _read_editable_text(xml_path)
        result.emulator = _emulator_in_text(before, system) if system else None
        only_groups, cloned = None, set()
        if result.emulator and games:
            pre, region, post = _scoped_region(before, result.emulator)
            region, names, added = _ensure_game_groups(region, games, clone=not is_mame_section(result.emulator))
            only_groups = {_xml_unescape(n).lower() for n in names.values()}
            cloned = {_xml_unescape(names[g]).lower() for g in added}
            after = pre + region + post
        if result.emulator or not system:
            after, result.xml_groups_changed = _transform_control_groups(
                after, result.emulator, lambda block: _randomize_group_block(block, non_black, is_dark, rng, result),
                groups=only_groups, cloned_groups=cloned)
            result.xml_groups_added = len(cloned)

    if not dry_run:
        result.xml_backup_path, result.backup_path = _write_colors(
            config, f"Random colors ({_scope_text(system, games) if with_xml else 'Colors.ini'})", backup,
            (xml_path, after if result.xml_groups_changed else None),
            (colors_ini_path, "".join(parts) if sections_updated else None))
    if with_xml and not games and result.changes:
        result.wheels_changed, result.games_changed = _count_recolored(config, system, before, after, updated)

    return result


# ─── Colors.ini multi-player key sync ─────────────────────────────────────────


#: Matches P{n}_BUTTON{i} / P{n}_JOYSTICK / P{n}_START / P{n}_COIN in controls.ini
_CONTROLS_PLAYER_KEY_RE = re.compile(
    r"^P(\d+)_(BUTTON\d+|JOYSTICK|START|COIN)\s*=",
    re.IGNORECASE,
)


@dataclass
class SyncPlayersResult:
    """Result of :func:`sync_player_colors`."""

    dry_run: bool = True
    colors_ini_path: Optional[Path] = None
    backup_path: Optional[Path] = None
    #: Number of ROM sections that had at least one key added.
    roms_updated: int = 0
    #: Total new ``P{n}_KEY=COLOR`` lines written across all ROMs.
    keys_added: int = 0
    #: ROMs in Colors.ini that have no controls.ini entry (skipped).
    roms_skipped_no_controls: int = 0
    #: ROMs that already had all player keys present (nothing to add).
    roms_skipped_complete: int = 0
    #: Total existing ``P{n}_KEY`` lines replaced when ``override=True``.
    keys_overwritten: int = 0
    #: Per-ROM breakdown: list of (rom_name, [added_key_strings])
    details: "list[tuple[str, list[str]]]" = field(default_factory=list)


def sync_player_colors(
    config: "Config",
    dry_run: bool = True,
    backup: bool = True,
    verbose: bool = False,
    override: bool = False,
) -> SyncPlayersResult:
    """Mirror P1 colors to all additional players based on ``controls.ini``.

    ``ledblinky generate`` writes ``Colors.ini`` sections that only include P1
    keys (``P1_BUTTON1``, ``P1_JOYSTICK``, ``P1_START``, ``P1_COIN``).  When
    ``controls.ini`` lists buttons for additional players (P2, P3, P4, …),
    those players have no color entries and LedBlinky lights their buttons using
    the XML fallback color rather than the game-specific palette chosen in
    ``Colors.ini``.

    This function closes that gap for **any number of players**:

    * For every ROM that has both a ``Colors.ini`` section and a
      ``controls.ini`` section, it inspects ``controls.ini`` to find all
      ``P{n}_KEY`` entries where ``n >= 2`` (P2, P3, P4, …).
    * Any such key that is **absent** from the ``Colors.ini`` section is added
      with the same color as the matching ``P1_KEY`` (e.g. ``P3_BUTTON1`` gets
      the same color as ``P1_BUTTON1``).
    * If ``P1_KEY`` itself is absent from ``Colors.ini`` (nothing to mirror
      from), that key is skipped — no defaults are invented.
    * Keys already present in ``Colors.ini`` for that ROM are **never**
      overwritten unless ``override=True``.
    * When ``override=True``, existing ``P{n≥2}`` entries are replaced with the
      current P1-mirrored color.  P1 keys are never affected.
    * ROMs with no ``controls.ini`` entry are left untouched.

    Run after ``ledblinky generate`` (and ``colors normalize`` if the output
    was in legacy hex format) to ensure all player buttons light correctly.

    Examples::

        spindoctor ledblinky colors sync-players            # preview
        spindoctor ledblinky colors sync-players --apply    # commit
        spindoctor ledblinky colors sync-players --apply --override  # replace existing P2+ entries
    """
    result = SyncPlayersResult(dry_run=dry_run)

    if not config.ledblinky_dir:
        raise ValueError(
            "ledblinky_dir not configured. "
            "Run: spindoctor config set ledblinky_dir <path>"
        )

    base = Path(config.ledblinky_dir)
    controls_ini_path = ledblinky_file(base, CONTROLS_INI_NAME)
    colors_ini_path = ledblinky_file(base, COLORS_INI_NAME)
    result.colors_ini_path = colors_ini_path

    if not controls_ini_path.exists():
        raise FileNotFoundError(
            f"controls.ini not found at {controls_ini_path}. "
            "Run: spindoctor ledblinky generate --apply"
        )
    if not colors_ini_path.exists():
        raise FileNotFoundError(
            f"colors.ini not found at {colors_ini_path}. "
            "Run: spindoctor ledblinky generate --apply"
        )

    # Parse controls.ini: for each ROM, collect the set of P{n}_KEY names
    # where n >= 2 (these are the keys we may need to add to Colors.ini).
    controls_sections = parse_existing_controls_ini(controls_ini_path)
    # Build: { rom_lower: { "P2_BUTTON1", "P2_JOYSTICK", ... } }
    controls_multi: dict[str, set[str]] = {}
    for rom, section in controls_sections.items():
        multi_keys: set[str] = set()
        for line in section.lines:
            m = _CONTROLS_PLAYER_KEY_RE.match(line.strip())
            if m and int(m.group(1)) >= 2:
                multi_keys.add(f"P{m.group(1)}_{m.group(2).upper()}")
        if multi_keys:
            controls_multi[rom.lower()] = multi_keys

    def _mirrored(rom: str, have: "dict[str, str]") -> "dict[str, str]":
        """The player 2+ keys to set in *rom*'s Colors.ini section."""
        needed = controls_multi.get(rom.lower())   # e.g. {"P2_BUTTON1", "P2_JOYSTICK"}
        if not needed:
            result.roms_skipped_no_controls += 1
            return {}
        to_write: "dict[str, str]" = {}
        for key in sorted(needed):
            if key in have and not override:
                continue
            color = have.get("P1_" + key.split("_", 1)[1])
            if color is not None:   # else nothing to mirror from
                to_write[key] = color
        if not to_write:
            result.roms_skipped_complete += 1
            return {}
        replaced = sum(key in have for key in to_write)
        result.roms_updated += 1
        result.keys_added += len(to_write) - replaced
        result.keys_overwritten += replaced
        result.details.append((rom, [f"{key}={color}" for key, color in to_write.items()]))
        return to_write

    new_text, _changed = _set_section_keys(_read_editable_text(colors_ini_path), _mirrored)

    if not dry_run and result.roms_updated > 0:
        if backup:
            result.backup_path = _backup(colors_ini_path, _config_backup_dir(config), before="Copy player 1's colors")
        _write_windows_text(colors_ini_path, new_text)

    return result


# ─── One color for a wheel, a game or the whole cabinet ───────────────────────
#
# ``colors randomize`` and ``admin-leds randomize`` spread colors out; this goes
# the other way: every button that lights for the games in scope gets the same
# palette color, in LEDBlinkyControls.xml (consoles and other non-MAME wheels,
# plus every wheel's in-game admin buttons) and Colors.ini (MAME ROMs).
#
# Only colors change.  Which buttons light is never touched: a control's
# inputCodes and alwaysActive, and the keys a Colors.ini section lists, stay as
# they are.  A button that is dark on purpose keeps its dark color (Black, or
# 0,0,0 / an all-zero palette entry), and a control with a blank color and no
# keys (it never lights) is left blank.

#: The in-game admin controls (Exit / Pause / Select) ``keep_admin`` leaves alone.
_ADMIN_CONTROL_NAMES = frozenset(ADMIN_LED_CONTROLS.values())

#: One Colors.ini player key line: (prefix incl. "=", value, trailing spaces).
_PLAYER_KEY_LINE_RE = re.compile(
    r"^(\s*P\d+_(?:BUTTON\d+|JOYSTICK|START|COIN)\s*=\s*)(.*?)(\s*)$",
    re.IGNORECASE,
)


@dataclass
class UnifyColorsResult:
    """Outcome of :func:`unify_colors`."""

    dry_run: bool
    color: str = ""
    system: Optional[str] = None
    games: "list[str]" = field(default_factory=list)
    keep_admin: bool = False
    #: Games whose own colors change: their XML groups and their ROM sections.
    own_groups: "list[str]" = field(default_factory=list)
    own_sections: "set[str]" = field(default_factory=set)
    controls_xml_path: Optional[Path] = None
    colors_ini_path: Optional[Path] = None
    #: The LEDBlinkyControls.xml section the wheel maps to (None: none found).
    emulator: Optional[str] = None
    #: Games in the wheel's database (None: no system, or no readable database).
    wheel_games: Optional[int] = None
    xml_groups_changed: int = 0
    xml_controls_changed: int = 0
    xml_groups_added: int = 0          # per-game groups copied from DEFAULT
    #: MAME games with no XML group of their own (only Colors.ini changes)
    games_without_group: "list[str]" = field(default_factory=list)
    ini_sections_changed: int = 0
    ini_keys_changed: int = 0
    ini_sections_old_format: int = 0   # ledcolorN= hex sections (not changed)
    kept_dark: int = 0                 # lit-able buttons left dark on purpose
    already: int = 0                   # buttons that have the color now
    #: Wheels that change, and their games that do (0 with *games* given).
    wheels_changed: int = 0
    games_changed: int = 0
    #: old color -> how many buttons had it (what the run replaces)
    replaced: "dict[str, int]" = field(default_factory=dict)
    xml_backup_path: Optional[Path] = None
    ini_backup_path: Optional[Path] = None

    @property
    def changes(self) -> int:
        return self.xml_controls_changed + self.ini_keys_changed + self.xml_groups_added

    @property
    def own_color_games(self) -> int:
        """How many games lose colors of their own, not their wheel's DEFAULT."""
        return len(self.own_groups) + len(self.own_sections - set(self.own_groups))


def _dark_color_test(config: Config):
    """Return ``is_dark(value)``: True for a color that shows as off or a dim
    glow — ``Black``, an all-zero palette entry, ``0,0,0`` or ``000000``."""
    palette: "dict[str, tuple[int, int, int]]" = {}
    path = Path(config.ledblinky_dir) / COLOR_RGB_NAME if config.ledblinky_dir else None
    if path is not None and path.exists():
        _, entries = parse_color_rgb_ini(path)
        palette = {e.name.lower(): (e.r, e.g, e.b) for e in entries}

    def is_dark(value: str) -> bool:
        v = value.strip()
        if v.lower() == "black":
            return True
        rgb = palette.get(v.lower())
        if rgb is not None:
            return not any(rgb)
        h = v[1:] if v.startswith("#") else v
        if re.fullmatch(r"[0-9A-Fa-f]{6}", h):
            return int(h, 16) == 0
        parts = [p.strip() for p in v.split(",")]
        if len(parts) >= 3 and all(p.isdigit() for p in parts):
            return not any(int(p) for p in parts[:3])
        return False

    return is_dark


def _unify_group_block(block: str, color: str, is_dark, keep_admin: bool,
                       result: UnifyColorsResult) -> str:
    """Give every control in one ``<controlGroup>`` that lights *color*."""
    def _one(m):
        ctrl = m.group(0)
        nm = re.search(r'\bname="([^"]*)"', ctrl)
        if keep_admin and nm and nm.group(1) in _ADMIN_CONTROL_NAMES:
            return ctrl
        cm = re.search(r'\bcolor="([^"]*)"', ctrl)
        if cm is None:
            return ctrl
        old = _xml_unescape(cm.group(1))
        if old == color:
            result.already += 1
            return ctrl
        im = re.search(r'\binputCodes="([^"]*)"', ctrl)
        has_keys = bool(im and im.group(1).replace("|", "").strip())
        if not old.strip():
            if not has_keys:
                return ctrl  # blank color and no key: it never lights
        elif is_dark(old):
            if has_keys:
                result.kept_dark += 1
            return ctrl
        result.xml_controls_changed += 1
        label = old or "(blank)"
        result.replaced[label] = result.replaced.get(label, 0) + 1
        return ctrl[: cm.start(1)] + _xml_attr(color) + ctrl[cm.end(1):]

    new = re.sub(r"<control\b[^>]*/>", _one, block)
    group = _GROUP_NAME_RE.match(block)
    if new != block and group and group.group(1).upper() != "DEFAULT":
        result.own_groups.append(_xml_unescape(group.group(1)).lower())
    return new


def _unify_colors_ini_text(text: str, sections: "Optional[set[str]]", color: str,
                           is_dark, result: UnifyColorsResult) -> str:
    """Give every player key of the Colors.ini sections in *sections* (lower
    case; None = every section) *color*.  Only existing keys change."""
    parts: "list[str]" = []
    for name, header, body in _split_ini_by_sections(text):
        if name is not None:
            parts.append(header)
        if name is None or (sections is not None and name.lower() not in sections):
            parts.extend(body)
            continue
        changed = 0
        player_keys = False
        new_body: "list[str]" = []
        for line in body:
            content = line.rstrip("\r\n")
            ending = line[len(content):]
            m = _PLAYER_KEY_LINE_RE.match(content)
            if m is None:
                new_body.append(line)
                continue
            player_keys = True
            old = m.group(2)
            if not old or old == color:
                result.already += bool(old)
                new_body.append(line)
                continue
            if is_dark(old):
                result.kept_dark += 1
                new_body.append(line)
                continue
            changed += 1
            result.replaced[old] = result.replaced.get(old, 0) + 1
            new_body.append(m.group(1) + color + m.group(3) + ending)
        if not player_keys and any(
            _LEDCOLOR_RE.match(ln.split("=", 1)[0].strip()) for ln in body if "=" in ln
        ):
            result.ini_sections_old_format += 1
        if changed:
            result.own_sections.add(name.lower())
            result.ini_sections_changed += 1
            result.ini_keys_changed += changed
        parts.extend(new_body)
    return "".join(parts)


def _wheel_game_names(config: Config, system: str) -> "Optional[list[str]]":
    """The game names in a wheel's HyperSpin database, or None if it can't be read."""
    if not config.databases_dir or not Path(config.databases_dir).exists():
        return None
    from .database import find_database, read_games

    if find_database(system, Path(config.databases_dir)) is None:
        return None
    try:
        return list(read_games(system, Path(config.databases_dir)).games)
    except Exception:  # noqa: BLE001 - an unreadable database means "unknown"
        return None


def _listed_games(config: Config, system: "Optional[str]", games: "list[str]") -> "Optional[list[str]]":
    """The games on the *system* wheel (None: no wheel, or no list of them to
    read). Raises ValueError when one of *games* isn't on it."""
    listed = _wheel_game_names(config, system) if system else None
    if games and listed is not None:
        known = {g.lower() for g in listed}
        missing = [g for g in games if g.lower() not in known]
        if missing:
            raise ValueError(
                f"Not on the {system} wheel: {', '.join(missing)}. "
                "Use the game's name as the wheel's database lists it."
            )
    return listed


def _mame_wheels_listing(config: Config, roms: "set[str]") -> "dict[str, int]":
    """The wheels LEDBlinky treats as MAME that list any of *roms* (lower
    case), and how many of them: the only wheels it reads Colors.ini for."""
    from .config import get_systems

    if not getattr(config, "databases_dir", None):
        return {}
    counts = {s: sum(g.lower() in roms for g in _wheel_game_names(config, s) or [])
              for s in get_systems(config) if is_mame_named(s)}
    return {s: n for s, n in counts.items() if n}


def _count_recolored(config: Config, system: "Optional[str]", before: str, after: str,
                     roms: "set[str]") -> "tuple[int, int]":
    """How many wheels get other colors, and how many of their games do.

    *before* and *after* are LEDBlinkyControls.xml's text. A game without a
    group of its own has its wheel's DEFAULT. *roms* (lower case) are the
    changed Colors.ini sections, which count on MAME wheels only."""
    from .config import get_systems

    def blocks(text: str) -> "dict[str, dict[str, str]]":
        out: "dict[str, dict[str, str]]" = {}
        for m in _EMULATOR_BLOCK_RE.finditer(text):
            groups = out.setdefault(_xml_unescape(m.group(1)), {})
            for block in _CONTROLGROUP_RE.findall(m.group(2)):
                gm = _GROUP_NAME_RE.match(block)
                if gm:
                    groups.setdefault(_xml_unescape(gm.group(1)).lower(), block)
        return out

    old, new = blocks(before), blocks(after)
    wheels = games = 0
    for wheel in [system] if system else get_systems(config):
        section = _emulator_in_text(before, wheel)
        groups, now = old.get(section or "", {}), new.get(section or "", {})
        changed = {name for name, block in groups.items() if now.get(name) != block}
        listed = _wheel_game_names(config, wheel) or []
        names = [(g.lower(), game_group_name(g).lower()) for g in listed]
        n = sum((group if group in groups else "default") in changed or (is_mame_named(wheel) and rom in roms)
                for rom, group in names)
        games += n
        wheels += bool(n or changed)
    return wheels, games


def _write_colors(config: Config, before: str, backup: bool,
                  *files: "tuple[Path, Optional[str]]") -> "list[Optional[Path]]":
    """Write the files that have a new text, as one change; returns each one's copy."""
    copies: "list[Optional[Path]]" = []
    with one_change(before):
        for path, text in files:
            copies.append(_backup(path, _config_backup_dir(config)) if backup and text is not None else None)
            if text is not None:
                _write_windows_text(path, text)
    return copies


def unify_colors(
    config: Config,
    color: str,
    system: "Optional[str]" = None,
    games: "Optional[list[str]]" = None,
    keep_admin: bool = False,
    dry_run: bool = True,
    backup: bool = True,
) -> UnifyColorsResult:
    """Give every lit button of one wheel, some of its games, or the whole
    cabinet the same palette color, without lighting or darkening any button.

    *system* is a HyperSpin wheel name.  Without it every control group in
    LEDBlinkyControls.xml and every Colors.ini section changes.  With it:

    * LEDBlinkyControls.xml: every group in the wheel's section (found as
      LEDBlinky finds it, see :func:`_emulator_in_text`), i.e. its DEFAULT
      and each game's own group.
    * Colors.ini: the sections named after the wheel's games (MAME ROMs).
      Colors.ini is keyed by ROM, so a ROM on two MAME wheels changes on both.

    *games* (needs *system*) narrows that to those games, as the wheel's
    database names them.  A game that has no group of its own in the XML gets
    a copy of the wheel's DEFAULT first, so the rest of the wheel keeps its
    colors, except in a MAME section (:func:`is_mame_section`), where a game's
    group lists the buttons it lights: there only an existing group changes,
    and the game's Colors.ini section.  *keep_admin* leaves the in-game
    Exit / Pause / Select colors as they are.

    Raises ValueError for an unknown or dark color, *games* without *system*,
    games the wheel's database doesn't list, or when neither file exists.
    """
    games = [g.strip() for g in (games or []) if g.strip()]
    result = UnifyColorsResult(dry_run=dry_run, system=system, games=list(games),
                               keep_admin=keep_admin)
    if not config.ledblinky_dir:
        raise ValueError(
            "ledblinky_dir not configured. Run: spindoctor config set ledblinky_dir <path>"
        )
    if games and not system:
        raise ValueError("--game needs --system (the wheel the game is on).")
    color = (color or "").strip()
    if not color:
        raise ValueError("Pick a color.")
    names = _palette_names(config)
    if names:
        by_lower = {n.lower(): n for n in names}
        if color.lower() not in by_lower:
            raise ValueError(
                f"Unknown color {color!r}. Available: {', '.join(sorted(names))}"
            )
        color = by_lower[color.lower()]
    is_dark = _dark_color_test(config)
    if is_dark(color):
        raise ValueError(f"{color} shows as off or a dim glow; pick a color that lights.")
    result.color = color

    led_dir = Path(config.ledblinky_dir)
    xml_path = led_dir / CONTROLS_XML_NAME
    ini_path = ledblinky_file(led_dir, COLORS_INI_NAME)
    if not xml_path.exists() and not ini_path.exists():
        raise ValueError(f"Neither {CONTROLS_XML_NAME} nor {COLORS_INI_NAME} found in {led_dir}")

    wheel_games = _listed_games(config, system, games)
    result.wheel_games = None if wheel_games is None else len(wheel_games)

    # ── LEDBlinkyControls.xml ────────────────────────────────────────────────
    before = text = ""
    if xml_path.exists():
        result.controls_xml_path = xml_path
        before = text = _read_editable_text(xml_path)
        emulator = None
        only_groups = None
        cloned_groups = set()
        proceed = True
        if system:
            emulator = _emulator_in_text(text, system)
            result.emulator = emulator
            proceed = emulator is not None
            if proceed and games:
                pre, region, post = _scoped_region(text, emulator)
                # A MAME game's group lists the buttons it lights, so a copy of
                # DEFAULT would light other buttons: only existing groups change.
                region, group_names, cloned = _ensure_game_groups(
                    region, games, clone=not is_mame_section(emulator))
                cloned_groups = {_xml_unescape(group_names[g]).lower() for g in cloned}
                result.games_without_group = [g for g in games if g not in group_names]
                text = pre + region + post
                only_groups = {_xml_unescape(n).lower() for n in group_names.values()}
        if proceed:
            text, result.xml_groups_changed = _transform_control_groups(
                text, emulator,
                lambda b: _unify_group_block(b, color, is_dark, keep_admin, result),
                groups=only_groups, cloned_groups=cloned_groups,
            )
            result.xml_groups_added = len(cloned_groups)
    after = text

    # ── Colors.ini ───────────────────────────────────────────────────────────
    ini_text = new_ini_text = ""
    if ini_path.exists():
        sections: "Optional[set[str]]" = None
        if games:
            sections = {g.lower() for g in games}
        elif system:
            sections = {g.lower() for g in (wheel_games or [])}
        if sections is None or sections:
            result.colors_ini_path = ini_path
            ini_text = _read_editable_text(ini_path)
            new_ini_text = _unify_colors_ini_text(ini_text, sections, color, is_dark, result)

    if not dry_run:
        result.xml_backup_path, result.ini_backup_path = _write_colors(
            config, f"One color: {color} ({_scope_text(system, games)})", backup,
            (xml_path, after if result.xml_controls_changed else None),
            (ini_path, new_ini_text if new_ini_text != ini_text else None))

    if not games and result.changes:
        result.wheels_changed, result.games_changed = _count_recolored(
            config, system, before, after, result.own_sections)
    return result


# ─── what the lights are set to now ───────────────────────────────────────────


@dataclass
class ColorsNow:
    """The colors set for one wheel or game (:func:`colors_now`)."""

    #: A game's lit colors in button order; a wheel's, the most used first.
    colors: "list[str]" = field(default_factory=list)
    #: exit / pause / select -> its colors, the most used first ("off" for dark)
    admin: "dict[str, list[str]]" = field(default_factory=dict)
    own: bool = False           # the game has colors of its own, not its wheel's
    games_with_own: int = 0     # of a wheel
    old_format: bool = False    # only hex colors, which LEDBlinky doesn't read

    @property
    def text(self) -> str:
        """``Red, Yellow, and Blue. Exit Red, Pause Yellow``"""
        shown = self.colors[:6]
        if len(self.colors) > len(shown):
            shown.append(f"{len(self.colors) - len(shown)} more")
        admin = [f"{name.capitalize()} {'mostly ' if len(colors) > 1 else ''}{colors[0]}"
                 for name, colors in self.admin.items()]
        return ". ".join(part for part in (and_list(shown), ", ".join(admin)) if part)


def and_list(names: "list[str]") -> str:
    if len(names) < 3:
        return " and ".join(names)
    return ", ".join(names[:-1]) + f", and {names[-1]}"


def _most_used(counts: "dict[str, int]") -> "list[str]":
    return sorted(counts, key=lambda name: (-counts[name], name.lower()))


def _group_colors(block: str, is_dark) -> "tuple[list[str], dict[str, str]]":
    """The lit button colors of one ``<controlGroup>``, and its Exit, Pause, and Select."""
    colors: "list[str]" = []
    admin: "dict[str, str]" = {}
    friendly = {control: name for name, control in ADMIN_LED_CONTROLS.items()}
    for ctrl in re.findall(r"<control\b[^>]*/>", block):
        name, color, active, keys = ((re.search(rf'\b{key}="([^"]*)"', ctrl) or [None, ""])[1]
                                     for key in ("name", "color", "alwaysActive", "inputCodes"))
        color = _xml_unescape(color).strip()
        if name in friendly:
            own = ADMIN_LED_OWN_KEYCODES[friendly[name]]
            dark = active == "0" and not any(key in own for key in keys.split("|"))
            admin.setdefault(friendly[name], "off" if dark or not color or is_dark(color) else color)
        elif color and not is_dark(color) and color not in colors:
            colors.append(color)
    return colors, admin


def colors_now(config: Config, system: str, game: "Optional[str]" = None) -> ColorsNow:
    """What a wheel's or a game's buttons are set to light. Read-only.

    Found as LEDBlinky finds it: a MAME game's colors are its Colors.ini
    section's, and any other's are its group's in LEDBlinkyControls.xml, or its
    wheel's DEFAULT."""
    now = ColorsNow()
    if not config.ledblinky_dir:
        return now
    led = Path(config.ledblinky_dir)
    is_dark = _dark_color_test(config)
    groups: "dict[str, str]" = {}
    xml_path = led / CONTROLS_XML_NAME
    if xml_path.exists():
        text = _read_editable_text(xml_path)
        emulator = _emulator_in_text(text, system)
        for block in _CONTROLGROUP_RE.findall(_scoped_region(text, emulator)[1] if emulator else ""):
            name = _GROUP_NAME_RE.match(block)
            if name:
                groups.setdefault(_xml_unescape(name.group(1)).lower(), block)

    sections: "dict[str, list[str]]" = {}
    ini_path = ledblinky_file(led, COLORS_INI_NAME)
    if is_mame_named(system) and ini_path.exists():
        listed = {g.lower() for g in ([game] if game else _wheel_game_names(config, system) or [])}
        for name, _header, body in _split_ini_by_sections(_read_editable_text(ini_path)):
            if name is None or name.lower() not in listed:
                continue
            keys = [m.group(2) for m in (_PLAYER_KEY_LINE_RE.match(line.rstrip("\r\n")) for line in body) if m]
            if keys:
                sections[name.lower()] = list(dict.fromkeys(c for c in keys if c and not is_dark(c)))
            else:
                now.old_format = now.old_format or any(_LEDCOLOR_RE.match(ln.split("=", 1)[0].strip())
                                                       for ln in body if "=" in ln)

    if game:
        group = groups.get(game_group_name(game).lower())
        colors, admin = _group_colors(group or groups.get("default", ""), is_dark)
        own = sections.get(game.lower())
        now.own = own is not None or group is not None
        # A MAME game doesn't light its wheel's DEFAULT buttons.
        now.colors = own if own is not None else colors if group or not is_mame_named(system) else []
        now.admin = {name: [color] for name, color in admin.items()}
        return now

    used: "dict[str, int]" = {}
    buttons: "dict[str, dict[str, int]]" = {}
    blocks = [_group_colors(block, is_dark) for block in groups.values()]
    for colors in list(sections.values()) + [colors for colors, _admin in blocks]:
        for color in colors:
            used[color] = used.get(color, 0) + 1
    for _colors, admin in blocks:
        for name, color in admin.items():
            counts = buttons.setdefault(name, {})
            counts[color] = counts.get(color, 0) + 1
    now.colors = _most_used(used)
    now.admin = {name: _most_used(buttons[name]) for name in ADMIN_LED_CONTROLS if name in buttons}
    now.games_with_own = len({game_group_name(name) for name in sections} | (set(groups) - {"default"}))
    return now
