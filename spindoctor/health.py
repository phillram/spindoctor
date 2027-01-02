"""Health-check / `spindoctor doctor` logic.

A self-contained module that inspects the local install — paths, configured
binaries, API credentials, XML DBs, match cache, RocketLauncher INIs,
LEDBlinky files — and reports each check as ✓ / ⚠ / ✗.

The companion ``--fix`` flag performs only safe, idempotent repairs:
prunes stale match-cache entries, creates missing media folder skeletons,
and regenerates a missing ``Global Emulators.ini``.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import threading
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

from .config import REQUIRED_FOLDERS, Config, get_rom_extensions, get_systems
from .database import find_database, games_kept, read_games
# The RocketLauncher Rom_Path lookup behind check_rom_paths, shared with `audit`.
from .mediafiles import Heads
from .rl_rom_paths import _RomLookup, _RomPick, _RomSource, _raw_game_names, _resolve_rom_path, _wheel_games
from .rocketlauncher import _read_rl_ini, _read_windows_text

if TYPE_CHECKING:
    from .videoflags import Scan


class Status(str, Enum):
    OK = "ok"
    WARN = "warn"
    FAIL = "fail"
    INFO = "info"


# Severity ordering: OK and INFO are both "fine"; WARN then FAIL escalate.
_STATUS_ORDER = {Status.OK: 0, Status.INFO: 0, Status.WARN: 1, Status.FAIL: 2}


def _worst(statuses) -> Status:
    """Return the most severe status in *statuses* (OK/INFO < WARN < FAIL)."""
    return max(statuses, key=lambda s: _STATUS_ORDER[s], default=Status.OK)


def _resolve_emu_path(emu_path: str, rl_dir: Path) -> list[Path]:
    """Resolve a Global Emulators.ini ``Emu_Path`` to local candidate paths for
    an existence check.

    Returns an **empty list** when the path can't be meaningfully checked on this
    OS (an absolute Windows drive path while running on POSIX, e.g. from a dev
    machine) — callers treat "no candidates" as "don't warn". A relative path
    (``..\\Emulators\\X``) is resolved against both the RocketLauncher ``Settings``
    dir (RL's own base for relative paths) and the RL root, and the caller warns
    only if *none* of the candidates exist — keeping false positives off cabinets
    whose emulators live on another drive.
    """
    from pathlib import PureWindowsPath

    pw = PureWindowsPath(emu_path)
    if pw.drive or pw.is_absolute():
        return [Path(emu_path)] if os.name == "nt" else []
    rel = Path(*pw.parts) if pw.parts else None
    if rel is None:
        return []
    return [
        _windows_case(Path(os.path.normpath(rl_dir / "Settings" / rel))),
        _windows_case(Path(os.path.normpath(rl_dir / rel))),
    ]


def _windows_case(path: Path) -> Path:
    """*path* as Windows would find it, ignoring case.

    RocketLauncher's paths are Windows paths, where ``Emulators\\daphne\\DAPHNE.EXE``
    is the same file as ``Emulators\\Daphne\\daphne.exe``.  On a case-sensitive
    file system each part that doesn't exist as spelled is swapped for the
    entry in its folder whose name matches ignoring case.  Unchanged on
    Windows, when the path exists as spelled, or when a part has no match.
    """
    if os.name == "nt" or path.exists():
        return path
    found = Path(path.parts[0])
    for part in path.parts[1:]:
        if not (found / part).exists():
            try:
                with os.scandir(found) as it:
                    matches = sorted(e.name for e in it if e.name.lower() == part.lower())
            except OSError:
                return path
            if not matches:
                return path
            part = matches[0]
        found = found / part
    return found


def _pc_app_exists(app_path: str) -> Optional[bool]:
    """Whether a PCLauncher ``Application=`` path exists on disk.

    Returns None when it can't be checked on this OS (an absolute Windows drive
    path while running on POSIX) so callers don't false-flag; True/False when the
    path is checkable (POSIX-style path, or any path on Windows).
    """
    if not app_path:
        return None
    from pathlib import PureWindowsPath

    if PureWindowsPath(app_path).drive:  # absolute Windows path (D:\...)
        return Path(app_path).exists() if os.name == "nt" else None
    return Path(app_path).exists()


@dataclass
class Check:
    name: str
    status: Status
    detail: str = ""
    fix: Optional[str] = None
    children: list["Check"] = field(default_factory=list)


@dataclass
class HealthReport:
    checks: list[Check] = field(default_factory=list)
    fixes_applied: list[str] = field(default_factory=list)

    def add(self, check: Check) -> None:
        self.checks.append(check)

    def overall(self) -> Status:
        worst = Status.OK
        order = {Status.OK: 0, Status.INFO: 0, Status.WARN: 1, Status.FAIL: 2}

        def visit(c: Check):
            nonlocal worst
            if order[c.status] > order[worst]:
                worst = c.status
            for ch in c.children:
                visit(ch)

        for c in self.checks:
            visit(c)
        return worst

    def count(self, status: Status) -> int:
        """How many findings have *status*. A check is only the heading of the
        ones inside it, so it counts when none of those has it."""
        def visit(check: Check) -> int:
            return sum(map(visit, check.children)) or int(check.status == status)

        return sum(map(visit, self.checks))


# ─── individual checks ────────────────────────────────────────────────────────


def check_paths(config: Config) -> Check:
    if config.load_error:
        # The paths are blank only because the file with them can't be read.
        return Check(name="Settings", status=Status.FAIL, detail=config.load_error)
    parent = Check(name="Paths", status=Status.OK)
    for key in REQUIRED_FOLDERS + ("ledblinky_dir",):
        value = getattr(config, key)
        problem = config.path_problem(key)
        if not value:
            required = key in REQUIRED_FOLDERS
            parent.children.append(Check(
                name=key, status=Status.FAIL if required else Status.WARN,
                detail="not set (required)" if required else "not set",
                fix=f"spindoctor config set {key} <path>",
            ))
        else:
            parent.children.append(Check(name=key, status=Status.FAIL if problem else Status.OK,
                                         detail=problem or value))
    parent.status = _worst(c.status for c in parent.children)
    return parent


def check_binaries(config: Config) -> Check:
    parent = Check(name="External binaries", status=Status.OK)

    if config.mame_executable:
        p = Path(config.mame_executable)
        bare = _bare_file_name(config.mame_executable)
        on_path = shutil.which(config.mame_executable) if bare else None
        if on_path:
            parent.children.append(Check(
                name="mame_executable", status=Status.OK, detail=f"{p}, found on PATH: {on_path}",
            ))
        elif bare:
            # Windows starts a bare name only from PATH, so a copy below the
            # Emulators folder doesn't run until its full path is saved.
            folders = _subfolders(Path(config.emulators_dir)) if config.emulators_dir else []
            names = (p.name, p.name + ".exe")
            found = next((f / name for f in folders for name in names if (f / name).is_file()), None)
            parent.children.append(Check(
                name="mame_executable", status=Status.FAIL,
                detail=f"{p} has no folder and isn't on PATH, so it can't be started"
                       + (f". There is one at {found}" if found else ""),
                fix=f'spindoctor config set mame_executable "{found or "FULL PATH"}"',
            ))
        else:
            problem = config.path_problem("mame_executable")
            parent.children.append(Check(
                name="mame_executable", status=Status.FAIL if problem else Status.OK,
                detail=problem or config.mame_executable,
            ))
    else:
        parent.children.append(Check(
            name="mame_executable", status=Status.WARN, detail="not configured",
            fix="spindoctor config set mame_executable /path/to/mame",
        ))

    if shutil.which("ffprobe"):
        parent.children.append(Check(
            name="ffprobe", status=Status.OK,
            detail="available (used for video duration)",
        ))
    else:
        parent.children.append(Check(
            name="ffprobe", status=Status.INFO,
            detail="not installed (native fallback used; install ffmpeg for accuracy)",
        ))

    parent.status = _worst(c.status for c in parent.children)
    return parent


def check_lxml() -> Check:
    try:
        import lxml  # noqa: F401
        return Check(
            name="lxml", status=Status.OK,
            detail="installed (XML round-trip preserves comments)",
        )
    except ImportError:
        return Check(
            name="lxml", status=Status.WARN,
            detail="not installed; XML comments will be lost on save",
            fix="pip install spindoctor[xml]",
        )


def check_archive_support() -> Check:
    """Surface which archive formats `verify` / `find-dupes` can read.

    .zip, .gz, and .chd are always available (stdlib + native parser).
    .7z and .rar are soft deps — install via ``pip install -e .[archives]``.
    """
    from . import archives

    status = archives.support_status()
    children: list[Check] = []
    missing: list[str] = []
    for kind in ("zip", "7z", "rar", "gz", "chd"):
        available, hint = status[kind]
        if available:
            detail = (
                "built-in" if kind in ("zip", "gz", "chd")
                else "installed"
            )
            children.append(Check(
                name=f".{kind}", status=Status.OK, detail=detail,
            ))
        else:
            missing.append(f".{kind}")
            children.append(Check(
                name=f".{kind}", status=Status.WARN,
                detail="not installed",
                fix=hint,
            ))
    parent = Check(name="Archive support", status=Status.OK, children=children)
    if missing:
        parent.status = Status.WARN
        parent.detail = (
            f"{', '.join(missing)} unavailable — "
            "install with `pip install -e .[archives]`"
        )
        parent.fix = "pip install -e .[archives]"
    else:
        parent.detail = "zip, 7z, rar, gz, chd"
    return parent


def check_preview_support() -> Check:
    """Surface whether Pillow is available for `spindoctor preview --format png`.

    Pillow is a soft dep — without it the HTML preview modes still work,
    but the PNG contact sheet falls back to HTML with a warning.
    """
    from . import preview as _preview

    if _preview.pillow_available():
        return Check(
            name="Preview support", status=Status.OK,
            detail="PIL installed (PNG contact sheets enabled)",
        )
    return Check(
        name="Preview support", status=Status.WARN,
        detail="PIL not installed; only HTML preview available",
        fix="pip install -e .[preview]",
    )


def check_databases(config: Config) -> Check:
    parent = Check(name="HyperSpin databases", status=Status.OK)
    if not config.hyperspin_dir or not Path(config.hyperspin_dir).is_dir():
        parent.status = Status.INFO
        parent.detail = "hyperspin_dir not configured; skipping"
        return parent

    systems = get_systems(config)
    if not systems:
        parent.status = Status.WARN
        parent.detail = "no systems detected"
        return parent

    bad = 0
    for sys_name in systems:
        xml_path = find_database(sys_name, config.databases_dir)
        if xml_path is None:
            parent.children.append(Check(
                name=sys_name, status=Status.WARN,
                detail="no DB XML found",
            ))
            continue
        try:
            n = len(read_games(sys_name, config.databases_dir).games)
        except Exception as e:  # noqa: BLE001
            # doctor must never crash on one bad/locked/mis-encoded file —
            # read_games only wraps parse errors as ValueError, but a live
            # cabinet can hand us PermissionError / UnicodeDecodeError too.
            bad += 1
            parent.children.append(Check(
                name=sys_name, status=Status.FAIL,
                detail=f"unreadable: {type(e).__name__}: {e}",
            ))
            continue
        if n == 0:
            parent.children.append(Check(
                name=sys_name, status=Status.WARN,
                detail=f"0 entries (empty database) · {xml_path.name}",
            ))
        else:
            parent.children.append(Check(
                name=sys_name, status=Status.OK,
                detail=f"{n} entries · {xml_path.name}",
            ))

    parent.status = Status.FAIL if bad else (
        Status.WARN if any(c.status == Status.WARN for c in parent.children) else Status.OK
    )
    return parent


def _match_cache_in_use(system: str, cached: list[str], config: Config,
                        look: Optional[_RomLookup]) -> Optional[set[str]]:
    """Lower-cased names of the games whose saved choices *system* still uses.

    A game on the wheel is, ROM or no ROM: ``fetch-meta`` fills the wheel from
    these choices. Any other is while it has a file or folder where
    RocketLauncher looks for the wheel's ROMs. None when that can't be told,
    such as with the ROMs' drive unplugged."""
    if look is not None and not look.rl_dir.is_dir():
        return None
    used: set[str] = set()
    if config.hyperspin_dir:
        if not config.databases_dir.is_dir():
            return None
        try:
            used = {name.lower() for name in read_games(system, config.databases_dir).games}
        except Exception:  # noqa: BLE001 - locked, damaged, or mis-encoded: can't tell
            return None
    left = [name for name in cached if name.lower() not in used]
    if not left:
        return used

    folders: list[Optional[Path]] = []
    if look is not None:
        overrides = look.game_overrides(system)
        for name in left:
            src = look.game_source(system, name, overrides)[0]
            for _el, folder in src.folders if src is not None else ():
                if folder not in folders:
                    folders.append(folder)
    own_dir = Path(config.roms_dir) / system
    if not folders and not own_dir.is_dir():
        return None
    for folder in folders:
        listed = look.listing(folder) if folder is not None else None
        if listed is None:
            return None
        used.update(os.path.splitext(name)[0] for name in listed[0])
        used.update(listed[1])
    # Case-insensitive: the cabinet's filesystem (NTFS) is case-insensitive,
    # so a ROM re-cased by a tagger must not read as a deleted (stale) entry.
    used.update(p.stem.lower() for p in own_dir.rglob("*") if p.is_file())
    return used


def check_match_cache(config: Config, fix: bool, fixes_applied: list[str]) -> Check:
    """Find match-cache entries pointing to ROMs that no longer exist."""
    from .matcher import CACHE_DIR as MATCH_CACHE_DIR
    cache_dir = MATCH_CACHE_DIR
    if not cache_dir.exists():
        return Check(name="Match cache", status=Status.OK, detail="no cache yet")
    if not config.roms_dir:
        # Without roms_dir every entry would look "stale" (rom_dir can't exist),
        # so an unguarded --fix would wipe the whole cache. Skip instead.
        return Check(
            name="Match cache", status=Status.INFO,
            detail="roms_dir not configured; skipping",
        )

    from ._utils import atomic_write_bytes

    look = _RomLookup(Path(config.rocketlauncher_dir)) if config.rocketlauncher_dir else None
    stale_total = 0
    files_touched = 0
    corrupt: list[str] = []
    unknown: list[str] = []
    for cache_file in sorted(cache_dir.glob("*.json")):
        system = cache_file.stem
        try:
            data = json.loads(cache_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            corrupt.append(f"{cache_file.name}: {exc}")
            continue
        if not isinstance(data, dict) or not data:
            continue
        in_use = _match_cache_in_use(system, list(data), config, look)
        if in_use is None:
            unknown.append(system)
            continue
        stale = [name for name in data if name.lower() not in in_use]
        if stale:
            stale_total += len(stale)
            files_touched += 1
            if fix:
                for name in stale:
                    data.pop(name, None)
                atomic_write_bytes(cache_file, json.dumps(data, indent=2).encode("utf-8"))
                fixes_applied.append(
                    f"pruned {len(stale)} stale entries from match_cache/{system}.json"
                )

    if corrupt:
        detail = f"{len(corrupt)} corrupt cache file(s): " + "; ".join(corrupt[:3])
        if len(corrupt) > 3:
            detail += f" (and {len(corrupt) - 3} more)"
        return Check(
            name="Match cache", status=Status.WARN,
            detail=detail,
            fix="Delete the corrupt files from ~/.spindoctor/match_cache/ and re-run.",
        )
    skipped = ""
    if unknown:
        more = f" and {len(unknown) - 3} more" if len(unknown) > 3 else ""
        skipped = (f"; kept every choice for {', '.join(unknown[:3])}{more}: "
                   "the ROM folder or the wheel's database can't be read")
    if stale_total == 0:
        return Check(name="Match cache", status=Status.INFO if unknown else Status.OK,
                     detail=f"no stale entries{skipped}")
    if fix:
        return Check(
            name="Match cache", status=Status.OK,
            detail=f"pruned {stale_total} stale entries across {files_touched} files{skipped}",
        )
    return Check(
        name="Match cache", status=Status.WARN,
        detail=f"{stale_total} stale entries across {files_touched} system(s){skipped}",
        fix="spindoctor doctor --apply",
    )


def check_global_emulators(
    config: Config, fix: bool, fixes_applied: list[str],
) -> Check:
    if not config.rocketlauncher_dir:
        return Check(
            name="Global Emulators.ini", status=Status.INFO,
            detail="rocketlauncher_dir not configured; skipping",
        )
    target = Path(config.rocketlauncher_dir) / "Settings" / "Global Emulators.ini"
    if target.exists():
        return Check(
            name="Global Emulators.ini", status=Status.OK, detail=str(target),
        )
    if fix:
        from .rocketlauncher import generate_global_emulators_ini
        try:
            p, _ = generate_global_emulators_ini(config, overwrite=False)
            fixes_applied.append(f"created {p}")
            return Check(
                name="Global Emulators.ini", status=Status.OK,
                detail=f"created: {p}",
            )
        except ValueError as e:
            return Check(
                name="Global Emulators.ini", status=Status.WARN, detail=str(e),
                fix="Configure at least one system's emulator/rom paths, then "
                    "re-run: spindoctor generate-config --global-emulators --apply",
            )
    return Check(
        name="Global Emulators.ini", status=Status.WARN,
        detail=f"missing: {target}",
        fix="spindoctor generate-config --global-emulators  (or doctor --apply)",
    )


def check_rocketlauncher_settings(config: Config) -> Check:
    """RocketLauncher's own settings that stop launches or slow every one down.

    Reads ``Settings/RocketLauncher.ini`` the way RocketLauncher does
    (case-insensitive sections and keys, relative paths resolved against the
    RocketLauncher folder):

    * **Virtual drive** — ``Virtual_Drive_Path`` must exist when any system
      mounts disc images through it.  ``Virtual_Drive_Enabled`` comes from
      ``Global RocketLauncher.ini``, overridden per system by
      ``Settings/<System>/RocketLauncher.ini`` (``use_global`` defers).  The
      usual break is DAEMON Tools Lite reinstalled into the *other* Program
      Files folder, so the fix names that path when the program is there.
    * **7-Zip** — RocketLauncher checks ``7z_Path`` at the start of every
      launch, whether or not 7z is enabled, so a stale path stops them all.
    * **Logging** — ``Logging_Level`` 4 (debug) and up slows every launch.
    * **Settings file** — damage to the file itself, or RocketLauncherUI as
      the front end of a HyperSpin cabinet (:mod:`spindoctor.rl_settings`).
    * **Shortcut wheel statistics** — Favorites, Recently Played and Most
      Played run two RocketLaunchers, which must not both save statistics.
    * **Play times** — RocketLauncher wipes a game's play time when it fails
      to start (:mod:`spindoctor.play_time_fix`).

    Diagnosis only: these are the user's RocketLauncher settings, so each
    finding names the file and key to edit.
    """
    name = "RocketLauncher settings"
    if not config.rocketlauncher_dir:
        return Check(name=name, status=Status.INFO,
                     detail="rocketlauncher_dir not configured; skipping")
    rl_dir = Path(config.rocketlauncher_dir)
    settings_dir = rl_dir / "Settings"

    # One listing of Settings/: top-level INIs by lower-cased name, plus the
    # per-system folders (each may hold its own RocketLauncher.ini).
    inis: dict[str, Path] = {}
    system_dirs: list[Path] = []
    try:
        with os.scandir(settings_dir) as it:
            for entry in it:
                if entry.is_dir():
                    system_dirs.append(Path(entry.path))
                elif entry.is_file():
                    inis[entry.name.lower()] = Path(entry.path)
    except OSError:
        pass
    rl_ini = inis.get("rocketlauncher.ini")
    if rl_ini is None:
        return Check(name=name, status=Status.INFO,
                     detail=f"no RocketLauncher.ini in {settings_dir}; skipping")

    # Main Menu wheels with no Settings/<System>/ folder have no per-system
    # value, so they follow the global Virtual_Drive_Enabled.
    folderless: list[str] = []
    if config.hyperspin_dir:
        from .rocketlauncher import SKIP_GENERATE_CONFIG

        have = {d.name.lower() for d in system_dirs}
        mm_path = Path(config.hyperspin_dir) / "Databases" / "Main Menu" / "Main Menu.xml"
        folderless = [
            w for w in _main_menu_wheels(mm_path)
            if w not in SKIP_GENERATE_CONFIG and w.lower() not in have
        ]

    settings = _read_rl_settings_ini(rl_ini)
    parent = Check(name=name, status=Status.OK, detail=str(rl_ini))
    parent.children.append(_check_rl_virtual_drive(
        settings, _read_rl_settings_ini(inis.get("global rocketlauncher.ini")),
        system_dirs, folderless, rl_ini, rl_dir,
    ))
    parent.children.append(_check_rl_7z_path(settings, rl_ini, rl_dir))
    parent.children.append(_check_rl_logging(settings, rl_ini))
    parent.children.append(_check_rl_settings_file(config))
    shortcuts = _check_shortcut_wheel_statistics(
        config, _read_rl_settings_ini(inis.get("global rocketlauncher.ini")), system_dirs)
    if shortcuts is not None:
        parent.children.append(shortcuts)
    play_times = _check_play_times(config)
    if play_times is not None:
        parent.children.append(play_times)
    parent.status = _worst(c.status for c in parent.children)
    return parent


def _check_rl_virtual_drive(
    settings: dict[str, dict[str, str]],
    global_settings: dict[str, dict[str, str]],
    system_dirs: list[Path],
    folderless: list[str],
    rl_ini: Path,
    rl_dir: Path,
) -> Check:
    name = "Virtual drive"
    raw = settings.get("virtual drive", {}).get("virtual_drive_path", "")
    exists = _rl_path_exists(raw, rl_dir) if raw else None
    if exists:
        return Check(name=name, status=Status.OK, detail=raw)
    if raw and exists is None:
        return Check(name=name, status=Status.INFO,
                     detail=f"can't check a Windows path from this OS: {raw}")

    # Empty or missing: that only matters if some system mounts through it.
    # RocketLauncher's default for a missing global switch is "false".  A
    # system's own value wins unless it is "use_global" (or absent); any other
    # value, blank included, means off for that system.
    global_on = global_settings.get("virtual drive", {}).get(
        "virtual_drive_enabled", "").lower() == "true"
    switched_on: list[str] = []
    inheriting: list[str] = []
    for d in system_dirs:
        value = _read_rl_settings_ini(d / "RocketLauncher.ini").get("virtual drive", {}).get(
            "virtual_drive_enabled", "use_global").lower()
        if value == "true":
            switched_on.append(d.name)
        elif value == "use_global" and global_on:
            inheriting.append(d.name)
    if global_on:
        inheriting.extend(folderless)
    # Systems switched on explicitly come first: they're usually the disc systems.
    users = sorted(switched_on, key=str.lower) + sorted(inheriting, key=str.lower)
    in_use = bool(users) or (global_on and not system_dirs)

    if not in_use:
        if exists is False:
            # Nothing mounts through it, so a stale path breaks nothing.
            return Check(
                name=name, status=Status.INFO,
                detail=f"Virtual_Drive_Path not found: {raw} (no system uses the virtual drive)",
                fix=_rl_twin_path_fix(raw, rl_dir, "Virtual_Drive_Path", "Virtual Drive", rl_ini),
            )
        return Check(name=name, status=Status.OK, detail="not used by any system")

    shown = ", ".join(users[:5]) + (f" and {len(users) - 5} more" if len(users) > 5 else "")
    if global_on:
        who = f"enabled globally ({len(users)} system(s): {shown})" if users else "enabled globally"
    else:
        who = f"enabled for {shown}"
    if not raw:
        return Check(
            name=name, status=Status.WARN,
            detail=f"Virtual_Drive_Path is empty but the virtual drive is {who}",
            fix=(f"Set Virtual_Drive_Path under [Virtual Drive] in {rl_ini}, "
                 "or turn Virtual_Drive_Enabled off"),
        )
    return Check(
        name=name, status=Status.WARN,
        detail=f"Virtual_Drive_Path not found: {raw} — {who}",
        fix=_rl_twin_path_fix(raw, rl_dir, "Virtual_Drive_Path", "Virtual Drive", rl_ini)
        or (f"Point Virtual_Drive_Path under [Virtual Drive] in {rl_ini} at your virtual-drive "
            "program (e.g. DTLite.exe), or turn Virtual_Drive_Enabled off for those systems"),
    )


def _check_rl_7z_path(
    settings: dict[str, dict[str, str]], rl_ini: Path, rl_dir: Path,
) -> Check:
    name = "7-Zip"
    # A blank or missing key falls back to RocketLauncher's bundled copy.
    raw = settings.get("7z", {}).get("7z_path", "") or r".\Module Extensions\7z.exe"
    exists = _rl_path_exists(raw, rl_dir)
    if exists is None:
        return Check(name=name, status=Status.INFO,
                     detail=f"can't check a Windows path from this OS: {raw}")
    if exists:
        return Check(name=name, status=Status.OK, detail=raw)
    return Check(
        name=name, status=Status.WARN,
        detail=f"7z_Path not found: {raw} — RocketLauncher stops every launch at this check",
        fix=_rl_twin_path_fix(raw, rl_dir, "7z_Path", "7z", rl_ini)
        or (f"Point 7z_Path under [7z] in {rl_ini} at 7z.exe "
            "(RocketLauncher ships one in its Module Extensions folder)"),
    )


def _check_rl_logging(settings: dict[str, dict[str, str]], rl_ini: Path) -> Check:
    name = "Logging"
    raw = settings.get("logging", {}).get("logging_level", "")
    if not raw:
        return Check(name=name, status=Status.OK,
                     detail="Logging_Level not set (RocketLauncher uses 3)")
    try:
        level = int(raw)
    except ValueError:
        return Check(name=name, status=Status.INFO,
                     detail=f"Logging_Level is not a number: {raw}")
    if level >= 4:
        return Check(
            name=name, status=Status.INFO,
            detail=(f"Logging_Level={level} (debug or higher) slows every launch; "
                    "2-3 still logs warnings and errors"),
            fix=f"Set Logging_Level=3 under [Logging] in {rl_ini} once you're done troubleshooting",
        )
    return Check(name=name, status=Status.OK, detail=f"Logging_Level={level}")


def _check_rl_settings_file(config: Config) -> Check:
    from . import rl_settings

    name = "Settings file"
    try:
        problems = rl_settings.check(config)
    except OSError as e:
        return Check(name=name, status=Status.WARN, detail=f"can't read RocketLauncher.ini: {e}")
    if not problems:
        return Check(name=name, status=Status.OK, detail="in order")
    if rl_settings.good_copy_path(config.rocketlauncher_dir).exists():
        fix = "Close HyperSpin, then run: spindoctor rl-settings --restore --apply"
    elif problems.damage:
        fix = ("Restore Settings\\RocketLauncher.ini from a backup "
               "(SpinDoctor has no good copy of it yet)")
    else:
        fix = ("Set Default_Plugin=HyperSpin and Default_Front_End_Path to HyperSpin.exe under "
               "[Settings] in Settings\\RocketLauncher.ini")
    return Check(name=name, status=Status.FAIL if problems.damage else Status.WARN,
                 detail="; ".join(problems.lines()), fix=fix)


def _check_shortcut_wheel_statistics(
    config: Config, global_settings: dict[str, dict[str, str]], system_dirs: list[Path],
) -> Optional[Check]:
    """None when the cabinet has no shortcut wheels."""
    from ._wheels import synthetic_names

    wanted = {n.lower() for n in synthetic_names(config)}
    wheels = [d for d in system_dirs if d.name.lower() in wanted]
    if not wheels:
        return None

    def value(settings: dict[str, dict[str, str]], default: str) -> str:
        return settings.get("statistics", {}).get("statistics_enabled", default).lower()

    # With no global switch, count statistics as on.
    global_on = value(global_settings, "true") == "true"
    on = []
    for d in wheels:
        own = value(_read_rl_settings_ini(d / "RocketLauncher.ini"), "use_global")
        if own == "true" or (own == "use_global" and global_on):
            on.append(d.name)
    name = "Shortcut wheel statistics"
    if not on:
        return Check(name=name, status=Status.OK, detail="off")
    return Check(
        name=name, status=Status.WARN,
        detail=(f"on for {', '.join(sorted(on, key=str.lower))}: their games run in a second "
                "RocketLauncher, and both save statistics at the same moment, which can damage files"),
        fix=("Rebuild these wheels, or set Statistics_Enabled=false under [Statistics] in "
             "Settings\\<wheel>\\RocketLauncher.ini"),
    )


def _check_play_times(config: Config) -> Optional[Check]:
    """None when RocketLauncher's statistics script isn't there."""
    from . import play_time_fix as ptf
    from ._wheels import synthetic_names

    plan = ptf.plan(config.rocketlauncher_dir, shortcut_wheels=synthetic_names(config))
    if plan.script == ptf.MISSING:
        return None
    name = "Play times"
    found = []
    if plan.script == ptf.NEEDS_FIX:
        found.append("a game that fails to start loses its saved play time")
    if plan.games:
        found.append(f"blank for {', '.join(plan.games[:5])}"
                     + (f" and {len(plan.games) - 5} more" if len(plan.games) > 5 else ""))
    elif plan.statistics:
        found.append("blank totals in " + ", ".join(c.path.name for c in plan.statistics[:5]))
    fix = "Run: spindoctor play-times --apply" if plan.changes else ""
    if plan.mixed_up:
        found.append("part of another file in " + ", ".join(p.name for p in plan.mixed_up))
        fix = "; ".join(filter(None, [fix, "restore the mixed-up files in Data\\Statistics from a backup"]))
    found += [f"can't read {line}" for line in plan.unreadable]
    if found:
        return Check(name=name, status=Status.WARN, detail="; ".join(found), fix=fix)
    if plan.script == ptf.UNKNOWN:
        return Check(name=name, status=Status.INFO,
                     detail="Lib\\Statistics.ahk isn't a version SpinDoctor knows, so it can't "
                            "tell whether a failed launch loses play time")
    return Check(name=name, status=Status.OK, detail="kept when a game fails to start")


def _read_rl_settings_ini(path: Optional[Path]) -> dict[str, dict[str, str]]:
    """``{section: {key: value}}`` from a RocketLauncher INI, names lower-cased.

    Same parsing as :func:`_read_rl_ini`; *path* may be None (no such file).
    """
    return _read_rl_ini(path) if path is not None else {}


def _rl_path_exists(value: str, rl_dir: Path) -> Optional[bool]:
    """Whether a path from a RocketLauncher INI exists on disk.

    Relative paths (``.\\Module Extensions\\7z.exe``) resolve against the
    RocketLauncher folder, as RocketLauncher resolves them.  Returns None when
    the path can't be checked here: an absolute Windows path on POSIX.
    """
    from pathlib import PureWindowsPath

    pw = PureWindowsPath(value)
    if pw.drive:
        return Path(value).exists() if os.name == "nt" else None
    if os.path.isabs(value):
        return Path(value).exists()
    return Path(os.path.normpath(os.path.join(str(rl_dir), *pw.parts))).exists()


def _rl_twin_path_fix(
    raw: str, rl_dir: Path, key: str, section: str, rl_ini: Path,
) -> Optional[str]:
    """Fix hint when a missing program is in the other Program Files folder.

    A program reinstalled as 64-bit (or as 32-bit) lands in ``Program Files``
    instead of ``Program Files (x86)`` (or the reverse), while RocketLauncher
    still points at the old one.  Returns the exact edit when the file exists
    there, else None.
    """
    import re

    x86 = re.compile(r"(^|[\\/])Program Files \(x86\)(?=[\\/]|$)", re.IGNORECASE)
    native = re.compile(r"(^|[\\/])Program Files(?=[\\/]|$)", re.IGNORECASE)
    if x86.search(raw):
        twin = x86.sub(lambda m: m.group(1) + "Program Files", raw, count=1)
    elif native.search(raw):
        twin = native.sub(lambda m: m.group(1) + "Program Files (x86)", raw, count=1)
    else:
        return None
    if not _rl_path_exists(twin, rl_dir):
        return None
    return f"Set {key}={twin} under [{section}] in {rl_ini} (found in the other Program Files folder)"


def check_ledblinky(config: Config) -> Check:
    if not config.ledblinky_dir:
        return Check(
            name="LEDBlinky", status=Status.INFO,
            detail="ledblinky_dir not configured",
        )
    base = Path(config.ledblinky_dir)
    parent = Check(name="LEDBlinky", status=Status.OK)
    from .ledblinky import (
        COLOR_RGB_NAME,
        COLORS_INI_NAME,
        CONTROLS_INI_NAME,
        SEARCH_MENU_NAMES,
        ledblinky_file,
        parse_ini_sections,
        scan,
    )
    for fname in (CONTROLS_INI_NAME, COLORS_INI_NAME):
        p = ledblinky_file(base, fname)
        if not p.exists():
            parent.children.append(Check(
                name=fname, status=Status.WARN,
                detail=f"missing: {p}",
            ))
        else:
            try:
                n = len(parse_ini_sections(p))
                parent.children.append(Check(
                    name=fname, status=Status.OK,
                    detail=f"{n} sections",
                ))
            except Exception as e:  # noqa: BLE001
                parent.children.append(Check(
                    name=fname, status=Status.WARN,
                    detail=f"{type(e).__name__}: {e}",
                ))

    # Color-RGB.ini — without it `ledblinky generate` silently degrades to the
    # legacy hex color format, which real LedBlinky can't read.
    rgb = base / COLOR_RGB_NAME
    if rgb.exists():
        parent.children.append(Check(
            name=COLOR_RGB_NAME, status=Status.OK, detail=str(rgb),
        ))
    else:
        parent.children.append(Check(
            name=COLOR_RGB_NAME, status=Status.WARN,
            detail="missing — `ledblinky generate` falls back to legacy hex colors LedBlinky can't read",
            fix="Add a named palette with: spindoctor ledblinky colors add ...",
        ))

    # Search/Genre/Favorites hook scan — a LedBlinky process hook in a menu's
    # Settings.ini starts or stops LEDBlinky.exe as that menu opens or closes.
    # LEDBlinkyControls.xml isn't consulted: LedBlinky never looks these menus
    # up there, so a missing entry for them is no risk.
    try:
        scan_res = scan(config, menus=SEARCH_MENU_NAMES)
    except Exception:  # noqa: BLE001 — a scan failure must not sink doctor
        scan_res = None
    if scan_res is not None:
        hooked = [mi["menu"] for mi in scan_res["menu_inis"] if mi["has_hooks"]]
        if hooked:
            parent.children.append(Check(
                name="Search/Genre/Favorites", status=Status.WARN,
                detail=f"LedBlinky process hook in the {', '.join(hooked)} menu Settings.ini",
                fix=f"spindoctor ledblinky fix --apply --menus {','.join(hooked)}",
            ))
        else:
            parent.children.append(Check(
                name="Search/Genre/Favorites", status=Status.OK,
                detail="no LedBlinky hooks in the menus' Settings.ini",
            ))
        # LedBlinky cuts a wheel name at its last dot before matching, so a
        # section named after the whole name (Tiger_Game.com) is never used.
        unreachable = scan_res.get("unreachable_sections") or []
        if unreachable:
            named = [s for s in unreachable if s["wheel"]]
            parent.children.append(Check(
                name="Wheel sections", status=Status.WARN,
                detail=(f"{len(unreachable)} LEDBlinkyControls.xml section(s) no wheel reaches "
                        f"(LedBlinky cuts wheel names at the last dot): "
                        + ", ".join(s["emuname"] for s in unreachable)),
                fix=("rename " + ", ".join(f"{s['emuname']} -> {s['use']}" for s in named)
                     + " (spindoctor ledblinky profiles --apply does)") if named
                    else "spindoctor ledblinky check",
            ))

    parent.status = _worst(c.status for c in parent.children)
    return parent


def check_api_creds(config: Config) -> Check:
    from .scraper import _SCREENSCRAPER_PLACEHOLDER_DEVIDS, SCREENSCRAPER_DEVELOPER_REQUEST_URL

    parent = Check(name="Metadata APIs", status=Status.OK)
    placeholder_devid = (config.screenscraper_devid or "") in _SCREENSCRAPER_PLACEHOLDER_DEVIDS
    if config.screenscraper_user and config.screenscraper_pass and placeholder_devid:
        # ScreenScraper refuses the bundled developer ID on every request,
        # whatever the user login, so a set login alone isn't "OK".
        parent.children.append(Check(
            name="ScreenScraper", status=Status.WARN,
            detail=(f"user: {config.screenscraper_user}; developer ID is the bundled "
                    "placeholder, which ScreenScraper refuses (HTTP 403)"),
            fix=(f"ask ScreenScraper for a developer ID on its forum ({SCREENSCRAPER_DEVELOPER_REQUEST_URL}), "
                 "then: spindoctor config set screenscraper_devid <id> "
                 "and screenscraper_devpassword <password>"),
        ))
    elif config.screenscraper_user and config.screenscraper_pass:
        parent.children.append(Check(
            name="ScreenScraper", status=Status.OK,
            detail=f"user: {config.screenscraper_user}",
        ))
    else:
        parent.children.append(Check(
            name="ScreenScraper", status=Status.INFO,
            detail="credentials not set",
        ))
    if config.thegamesdb_key:
        parent.children.append(Check(
            name="TheGamesDB", status=Status.OK,
            detail="API key configured",
        ))
    else:
        parent.children.append(Check(
            name="TheGamesDB", status=Status.INFO,
            detail="API key not set",
        ))
    return parent


def check_media_skeletons(
    config: Config, fix: bool, fixes_applied: list[str],
) -> Check:
    """For each known system, ensure Media/<System>/Images/ subdirs exist.

    Missing subdirs are not an error per se — but creating them lets RocketUI
    or external taggers drop files in without 'directory not found' errors.
    """
    if not config.hyperspin_dir or not Path(config.hyperspin_dir).is_dir():
        return Check(
            name="Media folders", status=Status.INFO,
            detail="hyperspin_dir missing; skipping",
        )
    needed = (
        ("Images", "Wheel"), ("Images", "Backgrounds"),
        ("Images", "Artwork1"), ("Images", "Artwork2"),
        ("Images", "Artwork3"), ("Video",), ("Video", "Trailers"),
        ("Sound",), ("Themes",),
    )
    systems = get_systems(config)
    missing = 0
    for sys_name in systems:
        for parts in needed:
            d = config.media_dir / sys_name / Path(*parts)
            if not d.exists():
                missing += 1
                if fix:
                    d.mkdir(parents=True, exist_ok=True)
    if missing == 0:
        return Check(
            name="Media folders", status=Status.OK,
            detail="skeleton complete",
        )
    if fix:
        fixes_applied.append(f"created {missing} media subfolder(s)")
        return Check(
            name="Media folders", status=Status.OK,
            detail=f"created {missing} skeleton folders",
        )
    return Check(
        name="Media folders", status=Status.INFO,
        detail=f"{missing} subfolders not created (cosmetic)",
        fix="spindoctor doctor --apply",
    )


def _main_menu_wheels(mm_path: Path) -> list[str]:
    """Real wheel names from Main Menu.xml.

    Excludes HyperSpin built-in entries carrying ``exe="true"`` (e.g. the
    ``Search`` entry), which are not selectable console/system wheels and have
    no Settings INI / database of their own.
    """
    if not mm_path.exists():
        return []
    try:
        tree = ET.parse(mm_path)
    except ET.ParseError:
        return []
    wheels: list[str] = []
    for g in tree.getroot().findall("game"):
        name = (g.get("name") or "").strip()
        if not name:
            continue
        if (g.get("exe") or "").strip().lower() == "true":
            continue  # built-in (Search) — not a wheel
        wheels.append(name)
    return wheels


def check_wheel_wiring(
    config: Config, fix: bool, fixes_applied: list[str],
) -> Check:
    """Per-wheel launch/open wiring for every system on the Main Menu.

    The install-wide checks (databases, Global Emulators.ini, media skeleton)
    can all pass while an individual wheel is still broken.  This walks
    ``Main Menu.xml`` and, for each wheel, verifies the pieces HyperSpin and
    RocketLauncher actually need at selection/launch time:

    * **HyperSpin ``Settings/<System>.ini``** — required to *open* the wheel;
      without it HyperSpin reports "Cannot find <System>.ini".  ``--fix`` writes
      the minimal INI (idempotent).
    * **``Media/<System>/Themes/default.zip``** — HyperSpin's per-console
      fallback theme; without it games with no theme of their own render blank.
      ``--fix`` installs the bundled blank theme.
    * **RocketLauncher emulator mapping** — a wheel with no ``Default_Emulator``
      (or one that resolves to no known executable) can't launch its games.
      Diagnosis only — SpinDoctor can't guess an uninstalled emulator.
    * **Database presence** — a Main-Menu wheel with no DB XML is an empty
      orphan.
    """
    if not config.hyperspin_dir or not Path(config.hyperspin_dir).is_dir():
        return Check(
            name="Wheel wiring", status=Status.INFO,
            detail="hyperspin_dir not configured; skipping",
        )

    from .rocketlauncher import (
        SKIP_GENERATE_CONFIG,
        _read_emulator_emu_path,
        _read_emulator_exe,
        _read_system_default_emulator,
        fill_default_theme,
        write_hyperspin_system_ini,
    )

    hs_dir = Path(config.hyperspin_dir)
    rl_dir = Path(config.rocketlauncher_dir) if config.rocketlauncher_dir else None
    mm_path = hs_dir / "Databases" / "Main Menu" / "Main Menu.xml"

    parent = Check(name="Wheel wiring", status=Status.OK)
    if not mm_path.exists():
        parent.status = Status.INFO
        parent.detail = f"no Main Menu.xml at {mm_path}; skipping"
        return parent
    wheels = _main_menu_wheels(mm_path)
    if not wheels:
        parent.status = Status.INFO
        parent.detail = "Main Menu.xml has no wheels"
        return parent

    for system in wheels:
        node = Check(name=system, status=Status.OK)

        # 1. HyperSpin Settings/<System>.ini — required to OPEN the wheel.
        ini_path = hs_dir / "Settings" / f"{system}.ini"
        if ini_path.exists():
            node.children.append(Check(
                name="HyperSpin settings INI", status=Status.OK, detail=str(ini_path),
            ))
        elif fix and write_hyperspin_system_ini(system, hs_dir) is not None:
            fixes_applied.append(f"wrote HyperSpin Settings/{system}.ini")
            node.children.append(Check(
                name="HyperSpin settings INI", status=Status.OK,
                detail=f"created: {ini_path}",
            ))
        else:
            node.children.append(Check(
                name="HyperSpin settings INI", status=Status.WARN,
                detail=f'missing — HyperSpin will report "Cannot find {system}.ini" on select',
                fix=f'spindoctor mainmenu add "{system}" --apply  (or doctor --apply)',
            ))

        # 2. Default console theme (Media/<System>/Themes/default.zip).
        theme_path = hs_dir / "Media" / system / "Themes" / "default.zip"
        if theme_path.exists():
            node.children.append(Check(
                name="Default theme", status=Status.OK, detail=str(theme_path),
            ))
        elif fix:
            status = fill_default_theme(hs_dir, system)
            if status == "installed":
                fixes_applied.append(f"installed default theme for {system}")
                node.children.append(Check(
                    name="Default theme", status=Status.OK, detail=f"created: {theme_path}",
                ))
            else:  # "no_asset" — bundled zip missing (should never happen in a real install)
                node.children.append(Check(
                    name="Default theme", status=Status.INFO,
                    detail="bundled theme_blank.zip missing from package",
                ))
        else:
            node.children.append(Check(
                name="Default theme", status=Status.INFO,
                detail="no default.zip (untheme'd games show a blank screen)",
                fix=f'spindoctor theme-fill --system "{system}" --default --apply  (or doctor --apply)',
            ))

        # 3. RocketLauncher emulator mapping — skip synthetic/PCLauncher wheels.
        if system in SKIP_GENERATE_CONFIG:
            node.children.append(Check(
                name="Emulator", status=Status.OK, detail="synthetic/PCLauncher wheel",
            ))
        elif rl_dir is None:
            node.children.append(Check(
                name="Emulator", status=Status.INFO,
                detail="rocketlauncher_dir not configured; skipping",
            ))
        else:
            emu = _read_system_default_emulator(system, rl_dir)
            if not emu:
                node.children.append(Check(
                    name="Emulator", status=Status.WARN,
                    detail="no Default_Emulator configured — games won't launch",
                    fix=(f'spindoctor config system set "{system}" --emulator <NAME> '
                         f'--rom-path <PATH>  then  spindoctor generate-config --apply'),
                ))
            elif emu == "PCLauncher":
                node.children.append(Check(
                    name="Emulator", status=Status.OK, detail="PCLauncher",
                ))
            elif not _read_emulator_exe(emu, rl_dir, system=system):
                node.children.append(Check(
                    name="Emulator", status=Status.WARN,
                    detail=f'"{emu}" not found in the wheel\'s Emulators.ini or Global Emulators.ini — games may not launch',
                    fix="Add the emulator to Settings/Global Emulators.ini with an Emu_Path=",
                ))
            else:
                # Emulator is registered — now confirm its binary exists on disk,
                # otherwise the wheel opens but nothing launches (stale Emu_Path
                # after an uninstall / drive-letter change).
                exe_name = _read_emulator_exe(emu, rl_dir, system=system)
                emu_path = _read_emulator_emu_path(emu, rl_dir, system=system)
                candidates = _resolve_emu_path(emu_path, rl_dir) if emu_path else []
                if candidates and not any(c.exists() for c in candidates):
                    node.children.append(Check(
                        name="Emulator", status=Status.WARN,
                        detail=f"{emu} exe not found on disk: {emu_path}",
                        fix=("Fix Emu_Path in the wheel's Emulators.ini or Settings/Global Emulators.ini, "
                             "or reinstall the emulator"),
                    ))
                else:
                    node.children.append(Check(
                        name="Emulator", status=Status.OK, detail=f"{emu} → {exe_name}",
                    ))

        # 4. Database presence — an orphan Main-Menu wheel with no DB is empty.
        if find_database(system, config.databases_dir) is None:
            node.children.append(Check(
                name="Database", status=Status.WARN,
                detail="no DB XML — wheel will be empty",
                fix=f'spindoctor add-system "{system}" --apply',
            ))

        node.status = _worst([c.status for c in node.children])
        parent.children.append(node)

    # Reverse orphans: systems fully set up under Databases/ but missing from the
    # Main Menu — invisible in HyperSpin even though all the work was done.
    from .mainmenu import discover_systems
    try:
        orphans = discover_systems(config)
    except Exception:  # noqa: BLE001
        orphans = []
    for system in orphans:
        parent.children.append(Check(
            name=system, status=Status.WARN,
            detail="set up in Databases/ but not on the Main Menu — invisible in HyperSpin",
            fix=f'spindoctor mainmenu add "{system}" --apply',
        ))

    parent.status = _worst([c.status for c in parent.children])
    return parent


def check_pc_launchability(config: Config) -> Check:
    """Verify per-game launch wiring for every PCLauncher system.

    ``check_wheel_wiring`` treats ``Default_Emulator=PCLauncher`` as automatically
    OK and never looks deeper.  This walks the per-game PCLauncher INIs — the
    layer that actually produces "Cannot find this Application" — and, per PC
    system, checks that every game in the database has an INI whose
    ``Application=`` path still exists on disk (the stale-drive-letter bug).
    PCLauncher also reads a game's ``[<game>]`` section from the wheel's shared
    ``PCLauncher/<System>.ini``, which is how the Toolkit wheel is set up.
    :class:`~spindoctor.pc_setup.PcSetup` decides, as it does for
    ``pc-rename``: a Steam or web address and a relative path count too.

    Diagnosis only: the fixes (`add-pc-system` / `pc-rename`) rewrite RL config
    and per-game INIs, which is too broad to fold into a blanket ``doctor --apply``
    — each finding names the exact command instead.
    """
    if not config.hyperspin_dir or not Path(config.hyperspin_dir).is_dir():
        return Check(name="PC games", status=Status.INFO,
                     detail="hyperspin_dir not configured; skipping")
    if not config.rocketlauncher_dir:
        return Check(name="PC games", status=Status.INFO,
                     detail="rocketlauncher_dir not configured; skipping")

    from .pc_setup import GONE, NOT_SET_UP, UNKNOWN, PcSetup
    from .rocketlauncher import SKIP_GENERATE_CONFIG, _read_system_default_emulator, _win_safe_stem

    rl_dir = Path(config.rocketlauncher_dir)
    mm_path = Path(config.hyperspin_dir) / "Databases" / "Main Menu" / "Main Menu.xml"
    pc_systems = [
        w for w in _main_menu_wheels(mm_path)
        if w not in SKIP_GENERATE_CONFIG
        and _read_system_default_emulator(w, rl_dir) == "PCLauncher"
    ]
    if not pc_systems:
        return Check(name="PC games", status=Status.INFO, detail="no PCLauncher systems")

    parent = Check(name="PC games", status=Status.OK)
    for system in pc_systems:
        node = Check(name=system, status=Status.OK)
        try:
            games = list(read_games(system, config.databases_dir).games)
        except Exception:  # noqa: BLE001 — DB integrity is check_databases' job
            games = []
        if not games:
            node.status = Status.INFO
            node.detail = "no games in database"
            parent.children.append(node)
            continue

        setup = PcSetup(system, config)
        ini_dir = setup.module.parent / system
        shared_ini = setup.module.parent / f"{system}.ini"
        missing_ini: list[str] = []
        stale_app: list[str] = []
        stale_shared: list[str] = []
        for name in games:
            own = (ini_dir / f"{_win_safe_stem(name)}.ini").exists()
            state = setup.state(name)
            # On Windows a drive that isn't there is usually an old drive letter;
            # elsewhere a Windows path can't be checked at all.
            if state == GONE or (state == UNKNOWN and os.name == "nt"):
                (stale_app if own else stale_shared).append(name)
            elif state == NOT_SET_UP and not own:
                missing_ini.append(name)

        total = len(games)
        if missing_ini:
            node.children.append(Check(
                name="per-game INIs", status=Status.FAIL,
                detail=f"{len(missing_ini)}/{total} games have no PCLauncher INI (e.g. {missing_ini[0]})",
                fix=(f"Add a section named after each game, with Application=, to {shared_ini}"
                     if shared_ini.is_file() else f'spindoctor add-pc-system "{system}" --apply'),
            ))
        if stale_shared:
            node.children.append(Check(
                name="Application paths", status=Status.FAIL,
                detail=(f"{len(stale_shared)}/{total} games' Application path is missing on disk "
                        f"(e.g. {stale_shared[0]})"),
                fix=f"Correct Application= in each game's section of {shared_ini}",
            ))
        if stale_app:
            node.children.append(Check(
                name="Application paths", status=Status.FAIL,
                detail=f"{len(stale_app)}/{total} games' Application path is missing on disk (e.g. {stale_app[0]})",
                # Plain --apply only writes missing INIs; the stale ones are
                # rewritten only with --overwrite-pclauncher.
                fix=(f'spindoctor pc-rename "{system}" --overwrite-pclauncher --apply   '
                     "(rewrites these games' INIs, replacing hand edits in them)"),
            ))
        if not node.children:
            node.detail = f"{total} game(s) OK"
        node.status = _worst([c.status for c in node.children])
        parent.children.append(node)

    parent.status = _worst(c.status for c in parent.children)
    return parent


# ─── PCLauncher INI text ─────────────────────────────────────────────────────
#
# PCLauncher waits for a game's window by ``FadeTitle`` (a title, often with
# ``ahk_class``).  RocketLauncher's AutoHotkey is an ANSI build: it compares
# the INI's raw bytes with the window title in the PC's code page, so a
# Japanese title is kept as its Shift-JIS bytes (on a Western PC they show as
# ``‚a‚`‚s‚s‚k‚d``).  An editor that re-saves the INI as UTF-8 swaps every
# byte it can't read for U+FFFD (``EF BF BD``): the bytes are gone, the window
# is never found, and RocketLauncher gives up with "There was an error waiting
# for the window" while the game runs behind the fade screen.

_UTF8_REPLACEMENT = b"\xef\xbf\xbd"


def _ini_lost_characters(path: Path) -> list[tuple[str, str]]:
    """``(section, key)`` of every line in *path* holding U+FFFD.

    Works on the raw bytes: decoding with ``errors="replace"`` would turn every
    intact Shift-JIS or cp1252 title into U+FFFD as well.  A UTF-16 INI (BOM)
    is decoded first.  Comment lines don't count; a damaged section name is
    reported with an empty key.
    """
    try:
        data = path.read_bytes()
    except OSError:
        return []
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        try:
            text = data.decode("utf-16")
        except UnicodeDecodeError:
            return []
        rows = [(line, "�" in line) for line in text.splitlines()]
    else:
        if data.startswith(b"\xef\xbb\xbf"):
            data = data[3:]
        rows = [(raw.decode("utf-8", errors="replace"), _UTF8_REPLACEMENT in raw) for raw in data.splitlines()]
    hits: list[tuple[str, str]] = []
    section = ""
    for line, lost in rows:
        s = line.strip().lstrip("﻿")
        if s.startswith("[") and "]" in s:
            section = s[1:s.index("]")].strip()
            if lost:
                hits.append((section, ""))
            continue
        if not lost or s.startswith((";", "#")):
            continue
        hits.append((section, s.split("=", 1)[0].strip()))
    return hits


def check_pclauncher_ini_text(config: Config) -> Check:
    """WARN for PCLauncher module INI values that lost bytes in a UTF-8 re-save.

    Looks at the INIs RocketLauncher reads for the wheels on the Main Menu:
    ``Modules\\PCLauncher\\PCLauncher.ini``, ``<System>.ini`` (the per-system
    module INI with a ``[<game>]`` section per game) and ``<System>\\*.ini``
    (per-game INIs), one ``os.scandir`` per folder.  Other INIs there (old
    ``... BACKUP.ini`` copies, removed wheels) are left alone, and so are the
    sections and per-game INIs of games the wheel's database doesn't list
    (when it lists any).  With no Main Menu it looks at every INI in the folder.

    Diagnosis only: the lost bytes can't be worked out from what is left, so
    the fix names the values to put back.
    """
    name = "PCLauncher INI text"
    if not config.rocketlauncher_dir:
        return Check(name=name, status=Status.INFO, detail="rocketlauncher_dir not configured; skipping")
    pcl = Path(config.rocketlauncher_dir) / "Modules" / "PCLauncher"
    try:
        entries = {e.name.lower(): e for e in os.scandir(pcl)}
    except OSError:
        return Check(name=name, status=Status.INFO, detail="no PCLauncher module folder")

    from .rocketlauncher import _win_safe_stem

    wheels: list[str] = []
    if config.hyperspin_dir:
        wheels = _main_menu_wheels(Path(config.hyperspin_dir) / "Databases" / "Main Menu" / "Main Menu.xml")
    if wheels:
        groups = [("PCLauncher.ini", None, ["pclauncher.ini"], [])] + [
            (w, w, [f"{w}.ini".lower()], [w.lower()]) for w in wheels
        ]
    else:
        groups = [(e.name, None, [k], []) for k, e in sorted(entries.items()) if e.is_file() and k.endswith(".ini")]
        groups += [(e.name, None, [], [k]) for k, e in sorted(entries.items()) if e.is_dir()]

    parent = Check(name=name, status=Status.OK)
    checked = 0
    for label, wheel, files, folders in groups:
        games: set[str] = set()
        if wheel and any(k in entries for k in files + folders):
            try:
                games = {g.lower() for g in read_games(wheel, config.databases_dir).games}
            except Exception:  # noqa: BLE001 — DB integrity is check_databases' job
                games = set()
        stems = {_win_safe_stem(g).lower() for g in games}
        found: list[str] = []
        paths: list[tuple[Path, str, bool]] = []  # (path, shown name, per-system module INI)
        for key in files:
            e = entries.get(key)
            if e is not None and e.is_file():
                paths.append((Path(e.path), e.name, True))
        for key in folders:
            e = entries.get(key)
            if e is None or not e.is_dir():
                continue
            try:
                inis = sorted((f for f in os.scandir(e.path) if f.is_file() and f.name.lower().endswith(".ini")),
                              key=lambda f: f.name.lower())
            except OSError:
                continue
            paths += [(Path(f.path), f"{e.name}\\{f.name}", False) for f in inis
                      if not stems or f.name[:-4].lower() in stems]
        for path, shown, module_ini in paths:
            checked += 1
            for section, key in _ini_lost_characters(path):
                # A [<game>] section RocketLauncher never reads can't break a launch
                # (a section name that lost characters itself is always shown).
                if (module_ini and games and section and "�" not in section
                        and section.lower() not in games | {"settings"}):
                    continue
                where = f"[{section}] {key}".rstrip() if section else key
                found.append(f"{shown} {where}")
        if found:
            more = f" (+{len(found) - 3} more)" if len(found) > 3 else ""
            parent.children.append(Check(
                name=label, status=Status.WARN,
                detail=(f"{len(found)} value(s) lost characters (U+FFFD), so RocketLauncher can't match them: "
                        + "; ".join(found[:3]) + more),
                fix=("put back each listed value's original bytes: copy the line from a backup of the INI, or "
                     "retype the window title in an editor that saves in the PC's ANSI code page (not UTF-8)"),
            ))

    if not parent.children:
        parent.detail = f"{checked} INI(s) OK" if checked else "no PCLauncher INIs for the Main Menu's wheels"
        if not checked:
            parent.status = Status.INFO
    else:
        parent.status = _worst(c.status for c in parent.children)
    return parent


# ─── PC game programs ────────────────────────────────────────────────────────
#
# A program that needs a DLL which isn't there never starts: Windows' loader
# ends it at once with STATUS_DLL_NOT_FOUND (0xC0000135) and shows a "System
# Error ... was not found" box naming the DLL (logged as System event 26,
# "Application Popup").  That happens when RocketLauncher starts the program
# too, and on a cabinet the box can open behind the frontend, so the screen
# looks frozen.  Every other check passes such a game: its INI and its
# program are there.  Antivirus quarantine is a common cause (replaced or
# emulated Steam DLLs, steam_api.dll above all), and so is a runtime the game
# expects Windows to have (OpenAL, Games for Windows Live's xlive.dll).  A
# WorkingFolder that doesn't hold the program stops the launch earlier, with
# AutoHotkey's "Failed attempt to launch program or document", and one that
# holds another file of the program's name starts that file instead.

_PCLAUNCHER_MODULE = "pclauncher.ahk"

# The module INI keys PCLauncher starts a program from (Application last
# reads as the game's own; the others run around it).
_PCLAUNCHER_PROGRAM_KEYS = ("Application", "PreLaunch", "PostLaunch", "PostExit")

# Microsoft's C/C++ runtimes that come from side-by-side assemblies
# (``%windir%\\WinSxS`` or a ``Microsoft.VC90.CRT`` folder beside the program)
# rather than the system folder.
_SXS_RUNTIME_PREFIXES = ("msvcr", "msvcp", "msvcm", "mfc", "atl", "vcomp")


@dataclass
class _PeImage:
    """What the loader needs from one Windows program or DLL."""
    bits: int                 # 32 or 64
    imports: list[str]        # statically imported DLLs, as the import table spells them


def _pe_image(path: Path) -> Optional[_PeImage]:
    """The bitness and import table of the PE file at *path*; None when it
    isn't one (a ``.bat``, an ``.ahk``, a damaged file).

    Reads only the headers, the section table and the import directory, so a
    200 MB game program costs a few small reads.  Delay-loaded DLLs aren't in
    the import table: the program loads those when it first uses them."""

    def u16(b: bytes, at: int) -> int:
        return int.from_bytes(b[at:at + 2], "little")

    def u32(b: bytes, at: int) -> int:
        return int.from_bytes(b[at:at + 4], "little")

    try:
        with open(path, "rb") as fh:
            def read(offset: int, size: int) -> bytes:
                fh.seek(offset)
                return fh.read(size)

            dos = read(0, 64)
            if len(dos) < 64 or dos[:2] != b"MZ":
                return None
            pe = u32(dos, 60)
            head = read(pe, 24)
            if len(head) < 24 or head[:4] != b"PE\0\0":
                return None
            sections, opt_size = u16(head, 6), u16(head, 20)
            opt = read(pe + 24, opt_size)
            magic = u16(opt, 0)
            if magic == 0x10B:
                bits, dirs = 32, 96
            elif magic == 0x20B:
                bits, dirs = 64, 112
            else:
                return None
            # NumberOfRvaAndSizes sits just before the data directories; the
            # import table is directory 1.
            if len(opt) < dirs + 16 or u32(opt, dirs - 4) < 2:
                return _PeImage(bits, [])
            table_rva = u32(opt, dirs + 8)
            raw = read(pe + 24 + opt_size, 40 * sections)
            spans = []
            for i in range(len(raw) // 40):
                s = raw[40 * i:40 * i + 40]
                spans.append((u32(s, 12), max(u32(s, 8), u32(s, 16)), u32(s, 20)))

            def offset(rva: int) -> Optional[int]:
                for va, size, start in spans:
                    if va <= rva < va + size:
                        return rva - va + start
                return None

            names: list[str] = []
            seen: set[str] = set()
            at = offset(table_rva) if table_rva else None
            while at is not None and len(seen) < 4096:
                entry = read(at, 20)
                if len(entry) < 20 or u32(entry, 12) == 0:
                    break  # the all-zero entry that ends the table
                where = offset(u32(entry, 12))
                if where is not None:
                    name = read(where, 256).split(b"\0", 1)[0].decode("ascii", errors="replace").strip()
                    if name and name.lower() not in seen:
                        seen.add(name.lower())
                        names.append(name)
                at += 20
            return _PeImage(bits, names)
    except OSError:
        return None


def _windows_dir() -> Optional[Path]:
    """``%SystemRoot%`` (``%windir%``) when it is a folder, else None."""
    for var in ("SystemRoot", "windir"):
        value = os.environ.get(var, "")
        if value and Path(value).is_dir():
            return Path(value)
    return None


@dataclass
class _PcProgram:
    """One program PCLauncher starts for a game, and what it lacks."""
    game: str
    key: str                  # Application / PreLaunch / PostLaunch / PostExit
    path: Path
    ini: Optional[Path]       # the module INI the key came from
    bits: int = 0
    missing: list[str] = field(default_factory=list)        # "steam_api.dll" or "binkw32.dll (for x.dll)"
    wrong_bits: list[str] = field(default_factory=list)     # "x.dll is 64-bit"
    plugins: list[str] = field(default_factory=list)        # Unity plugin DLLs' missing DLLs
    loaded: set[str] = field(default_factory=set)            # own DLLs the loader loads up front (normcase)


class _DllSearch:
    """Where Windows' loader finds a program's DLLs, in its order (safe DLL
    search mode): the program's folder, the system folder for the program's
    bitness (``SysWOW64`` for a 32-bit program on 64-bit Windows, else
    ``System32``), the Windows folder, the folder the program starts in, then
    ``PATH``.  PCLauncher starts every program by its file name inside its
    start folder, so that is always the program's own folder here.
    ``api-ms-*`` / ``ext-ms-*`` names are API sets Windows maps itself, and
    Microsoft's C runtimes may come from side-by-side assemblies.  Every
    folder is listed once per run (:meth:`_RomLookup.listing`) and every file
    parsed once."""

    def __init__(self, look: _RomLookup, windows: Path):
        self.look = look
        self.windows = windows
        # A 32-bit Python on 64-bit Windows sees SysWOW64 under System32's name;
        # Sysnative is the real System32 then.
        native = windows / "Sysnative"
        self.system = {
            64: native if look.listing(native) is not None else windows / "System32",
            32: windows / "SysWOW64" if look.listing(windows / "SysWOW64") is not None else windows / "System32",
        }
        self.path = [Path(p) for p in os.environ.get("PATH", "").split(os.pathsep) if p.strip()]
        self._images: dict[str, Optional[_PeImage]] = {}
        self._sxs: Optional[list[str]] = None

    def image(self, path: Path) -> Optional[_PeImage]:
        key = os.path.normcase(str(path))
        if key not in self._images:
            self._images[key] = _pe_image(path)
        return self._images[key]

    def _in(self, folder: Path, name: str) -> Optional[Path]:
        lst = self.look.listing(folder)
        real = lst[0].get(name.lower()) if lst is not None else None
        return folder / real if real is not None else None

    def _side_by_side(self, name: str, bits: int, home: Path) -> bool:
        """Whether *name* is a C runtime found as a side-by-side assembly: a
        ``Microsoft.*`` folder beside the program, or ``WinSxS``."""
        if not name.lower().startswith(_SXS_RUNTIME_PREFIXES):
            return False
        lst = self.look.listing(home)
        if lst is not None and any(self._in(home / sub, name) for low, sub in lst[1].items()
                                   if low.startswith("microsoft.")):
            return True
        if self._sxs is None:
            sxs = self.look.listing(self.windows / "WinSxS")
            self._sxs = [real for low, real in (sxs[1].items() if sxs else [])
                         if low.startswith(("x86_microsoft.vc", "amd64_microsoft.vc"))]
        arch = "x86_" if bits == 32 else "amd64_"
        return any(self._in(self.windows / "WinSxS" / sub, name)
                   for sub in self._sxs if sub.lower().startswith(arch))

    def find(self, name: str, bits: int, home: Path, first: Optional[Path] = None,
             ) -> tuple[Optional[Path], bool]:
        """``(file, own)``: where the loader finds DLL *name* for a *bits*-bit
        program in *home* (*first*: a folder searched before the rest, a
        Unity plugin's own), and whether that is one of the game's own
        folders.  ``(None, False)`` when it is nowhere."""
        low = name.lower()
        if low.startswith(("api-ms-", "ext-ms-")):
            return self.system[bits] / name, False
        for folder, own in ([(first, True)] if first else []) + [
            (home, True), (self.system[bits], False), (self.windows, False),
        ] + [(p, False) for p in self.path]:
            hit = self._in(folder, name)
            if hit is not None:
                return hit, own
        if self._side_by_side(name, bits, home):
            return self.windows / "WinSxS" / name, False
        return None, False

    def on_search_path(self, name: str) -> bool:
        """Whether Windows finds the program *name* by its bare name outside
        the start folder: in the system folders, the Windows folder or
        ``PATH`` (``notepad.exe``)."""
        return any(self._in(folder, name) is not None
                   for folder in [self.system[64], self.system[32], self.windows] + self.path)

    def check(self, program: _PcProgram, image: _PeImage) -> None:
        """Fill *program*'s ``missing`` / ``wrong_bits``: every DLL the program
        imports, and every DLL those of its own folders import in turn (the
        loader loads them all before the program runs)."""
        home = program.path.parent
        queue = [(program.path, image)]
        done = program.loaded
        done.add(os.path.normcase(str(program.path)))
        while queue:
            path, img = queue.pop(0)
            needer = "" if path == program.path else f" (for {path.name})"
            for name in img.imports:
                hit, own = self.find(name, image.bits, home)
                if hit is None:
                    program.missing.append(name + needer)
                    continue
                if not own or os.path.normcase(str(hit)) in done:
                    continue
                done.add(os.path.normcase(str(hit)))
                dll = self.image(hit)
                if dll is None:
                    continue
                if dll.bits != image.bits:
                    program.wrong_bits.append(f"{hit.name} is {dll.bits}-bit")
                    continue
                queue.append((hit, dll))

    def unity_plugins(self, program: _PcProgram, image: _PeImage) -> bool:
        """Whether *program* is a Unity game (a ``<program>_Data`` folder
        beside it), filling ``plugins`` for one.

        Unity games load their native plugins while running: the DLLs in
        ``<program>_Data\\Plugins`` (or its ``x86`` / ``x86_64`` folder), and
        DLLs beside the program that it doesn't import, so the import table
        doesn't name them.  ``plugins`` gets the DLLs those import that are
        nowhere (looked for beside the plugin first, as Unity's Mono loads
        them, and among the game's other plugins).  Call after :meth:`check`."""
        home = program.path.parent
        data = home / f"{program.path.stem}_Data"
        if self.look.listing(data) is None:
            return False
        plugins = data / "Plugins"
        lst = self.look.listing(plugins)
        groups = []
        if lst is not None:
            arch = "x86" if image.bits == 32 else "x86_64"
            groups = [(f, self._dlls(f)) for f in [plugins] + ([plugins / lst[1][arch]] if arch in lst[1] else [])]
        groups.append((home, [p for p in self._dlls(home) if os.path.normcase(str(p)) not in program.loaded]))
        own = {p.name.lower() for _f, dlls in groups for p in dlls}
        for folder, dlls in groups:
            for plugin in dlls:
                img = self.image(plugin)
                if img is None or img.bits != image.bits:
                    continue  # the other bitness's copy, or not a DLL
                for name in img.imports:
                    if name.lower() in own:
                        continue
                    hit, _own = self.find(name, image.bits, home, first=None if folder == home else folder)
                    entry = f"{name} (for {plugin.name})"
                    if hit is None and entry not in program.plugins:
                        program.plugins.append(entry)
        return True

    def _dlls(self, folder: Path) -> list[Path]:
        lst = self.look.listing(folder)
        return [folder / real for low, real in sorted((lst[0] if lst else {}).items()) if low.endswith(".dll")]


def _is_uninstaller(path: Path) -> bool:
    """``unins000.exe`` (Inno Setup), ``uninstall.exe``, ``uninst.exe``…"""
    low = path.name.lower()
    return low.startswith("unins") and low.endswith(".exe")


def _pc_program_target(value: str) -> Optional[str]:
    """*value* (a PCLauncher program key) as a path to check, or None for a
    URL or Steam browser link (the module runs those as they are: it tests
    ``"http"`` / ``"ste"`` at the start, ignoring case)."""
    value = value.strip().strip('"').strip()
    if not value or value[:4].lower() == "http" or value[:3].lower() == "ste":
        return None
    return value


def _bare_file_name(value: str) -> bool:
    """Whether a program key names just a file (``setup.exe``), no folder."""
    from pathlib import PureWindowsPath

    pw = PureWindowsPath(value)
    return not pw.drive and not pw.root and len(pw.parts) == 1


def _same_folder(a: Path, b: Path) -> bool:
    """Whether *a* and *b* name one folder: the same path ignoring case, else
    the same folder on disk (a short 8.3 name, a junction, a symbolic link)."""
    if os.path.normcase(str(a)) == os.path.normcase(str(b)):
        return True
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _on_unmounted_drive(value: str, look: _RomLookup) -> bool:
    """Whether *value* is on a drive that can't be listed now: one with no
    disc in it, or a virtual drive letter that exists only while mounted."""
    from pathlib import PureWindowsPath

    drive = PureWindowsPath(value).drive
    return bool(drive) and look.listing(Path(drive + "\\")) is None


def _wheel_pc_programs(
    system: str, look: _RomLookup, databases_dir: Path, search: Optional[_DllSearch],
) -> Optional[Check]:
    """One wheel's node for :func:`check_pc_game_programs`; None when none of
    its games starts through PCLauncher."""

    def pclauncher(src: Optional[_RomSource]) -> bool:
        module = look.module_file(src) if src is not None and not src.stops else None
        return module is not None and module.name.lower() == _PCLAUNCHER_MODULE

    overrides = look.game_overrides(system)
    own = look.source(system)
    if not pclauncher(own) and not any(
        pclauncher(look.source(other, emu) if other and other.lower() != system.lower()
                   else look.source(system, emu) or own)
        for emu, other in overrides.values()
    ):
        return None

    games, _raw = _wheel_games(system, databases_dir)
    node = Check(name=system, status=Status.OK)
    checked: set[str] = set()
    programs: list[_PcProgram] = []
    uninstallers: list[_PcProgram] = []
    absent: list[_PcProgram] = []
    misplaced: list[tuple[_PcProgram, str, Path, Optional[Path]]] = []  # (program, WorkingFolder, folder, its INI)
    elsewhere: list[tuple[_PcProgram, Path, Optional[Path]]] = []  # (program, its Application, WorkingFolder's INI)
    other = 0           # Steam / URL / script (.ahk, .bat): no import table to read
    on_disc = 0         # on a DiscImage that is only there once PCLauncher mounts it
    unity = 0
    uncheckable = False
    for name in games:
        src, _other = look.game_source(system, name, overrides)
        if src is None or src.stops:
            continue  # RL stops before any module runs (the ROM paths check)
        module = look.module_file(src, name)
        if module is None or module.name.lower() != _PCLAUNCHER_MODULE or not look.exists(module):
            continue
        # PCLauncher reads each key with moduleIni.Read(dbName, key): the game's
        # own <System>\<game>.ini, then <System>.ini, then PCLauncher.ini.
        setting = {key: look.module_setting(module, src.system, name, [name], key)
                   for key in _PCLAUNCHER_PROGRAM_KEYS + ("SteamID", "WorkingFolder", "OriginGame", "DiscImage")}
        steam = bool(setting["SteamID"][0])
        if steam:
            other += 1  # Steam starts the game; the other keys still run
        folder = setting["WorkingFolder"][0].strip('"').strip()
        work = _resolve_rom_path(folder, look.rl_dir) if folder else None
        # Origin starts the game itself, and a DiscImage game's program may be
        # on the mounted disc: neither goes through the plain start below.
        disc = bool(setting["DiscImage"][0])
        plain = not setting["OriginGame"][0] and not disc
        read_any = False
        for key in _PCLAUNCHER_PROGRAM_KEYS:
            value, ini = setting[key]
            if key == "Application" and steam:
                continue
            target = _pc_program_target(value)
            if target is None:
                if value and key == "Application":
                    other += 1
                continue
            if disc and key == "Application" and _bare_file_name(target):
                # PCLauncher takes a bare Application name as the root of the
                # mounted image, not the RocketLauncher folder.
                on_disc += 1
                continue
            full = _resolve_rom_path(target, look.rl_dir)
            if full is None:
                uncheckable = True
                continue
            program = _PcProgram(name, key, full, ini)
            if key == "Application" and _is_uninstaller(full):
                uninstallers.append(program)
            if not look.exists(full):
                if disc and _on_unmounted_drive(target, look):
                    # PCLauncher mounts DiscImage before it looks for its
                    # programs, so one on the virtual drive is there by then.
                    on_disc += 1
                else:
                    absent.append(program)
                continue
            if key == "Application" and plain and work is not None:
                # RocketLauncher's Process.Run() starts it as
                #   Run, "<file name>", <WorkingFolder or the program's folder>
                # with no UseErrorLevel (PreLaunch/PostLaunch/PostExit always
                # start in their own folder), so the copy that runs is the one
                # in WorkingFolder, and with none there AutoHotkey stops the
                # module: "Failed attempt to launch program or document".
                lst = look.listing(work)
                there = lst[0].get(full.name.lower()) if lst is not None else None
                if there is not None:
                    if not _same_folder(full.parent, work):
                        # Another file of that name (a game that ships its own
                        # copy of the engine): it starts, not Application.
                        elsewhere.append((program, full, setting["WorkingFolder"][1]))
                    program.path = full = work / there
                elif not look.exists(look.rl_dir / full.name) and not (
                        search is not None and search.on_search_path(full.name)):
                    misplaced.append((program, folder, work, setting["WorkingFolder"][1]))
            if search is None:
                continue
            image = search.image(full)
            if image is None:
                if key == "Application":
                    other += 1  # .ahk / .bat / .lnk: no import table
                continue
            program.bits = image.bits
            search.check(program, image)
            if key == "Application" and search.unity_plugins(program, image):
                unity += 1
            read_any = True
            if program.missing or program.wrong_bits or program.plugins:
                programs.append(program)
        if read_any:
            checked.add(name)

    def where(p: _PcProgram) -> str:
        return f"{p.game}: {p.path.name}" + ("" if p.key == "Application" else f" ({p.key})")

    total = len(checked)
    if misplaced:
        p, value, work, ini = misplaced[0]
        node.children.append(Check(
            name="Start folder", status=Status.FAIL,
            detail=(f"{len(misplaced)} game(s) won't start: PCLauncher starts the program by its file name "
                    "inside WorkingFolder, which doesn't hold it, so AutoHotkey stops the module with "
                    "\"Failed attempt to launch program or document\" and RocketLauncher waits for it "
                    "forever (the error box can sit behind the frontend): "
                    + _some([f"{g.game}: {g.path.name} isn't in {w}" for g, _v, w, _i in misplaced], 5)),
            fix=(f"Set WorkingFolder={p.path.parent} under [{p.game}] in {ini}, or remove the line (the "
                 "program then starts in its own folder). A game that must start somewhere else needs a "
                 "launcher (.bat) in that folder"),
        ))
    if elsewhere:
        p, app, ini = elsewhere[0]
        node.children.append(Check(
            name="Other copy in start folder", status=Status.WARN,
            detail=(f"{len(elsewhere)} game(s) start another copy of their program: PCLauncher starts the "
                    "program by its file name inside WorkingFolder, and WorkingFolder holds another file of "
                    "that name, so RocketLauncher starts that one, not Application (with its own settings and "
                    "DLLs): " + _some([f"{g.game}: {g.path} starts, not {a}" for g, a, _i in elsewhere], 5)),
            fix=(f"Set WorkingFolder={app.parent} under [{p.game}] in {ini}, or remove the line (the program "
                 f"then starts in its own folder). If the {p.path.name} in WorkingFolder is the one to start, "
                 "point Application at it instead"),
        ))
    missing = [p for p in programs if p.missing]
    if missing:
        rows = [f"{where(p)} needs {', '.join(p.missing)}" for p in missing]
        games_hit = len({p.game for p in missing})
        node.children.append(Check(
            name="Missing DLLs", status=Status.FAIL,
            detail=(f"{games_hit}/{total} games have a program that can't start: it needs a DLL that isn't "
                    "there, so Windows ends it at once (0xC0000135) with a \"System Error ... was not "
                    "found\" box, also when RocketLauncher starts it. The program waits on that box, which "
                    f"on a cabinet can open behind the frontend, so the screen looks frozen. {_some(rows, 5)}"),
            fix=(f"Put each DLL back beside the program ({missing[0].path.parent}), from the game's own "
                 "install, or install the runtime it comes with (OpenAL, Games for Windows Live). "
                 "Antivirus quarantine is a common cause, especially of steam_api.dll: check its history "
                 "(and decide whether you trust the file) before restoring it. Windows logs each box as "
                 "System event 26 (\"Application Popup\")"),
        ))
    wrong = [p for p in programs if p.wrong_bits]
    if wrong:
        rows = [f"{where(p)} is {p.bits}-bit, {', '.join(p.wrong_bits)}" for p in wrong]
        node.children.append(Check(
            name="DLL bitness", status=Status.FAIL,
            detail=(f"{len({p.game for p in wrong})}/{total} games have a program that can't start: a DLL "
                    f"beside it is built for the other bitness (0xC000007B): {_some(rows, 5)}"),
            fix=f"Replace each DLL in {wrong[0].path.parent} with the game's own copy (same bitness as the program)",
        ))
    plugins = [p for p in programs if p.plugins]
    if plugins:
        rows = [f"{where(p)}: {', '.join(p.plugins)}" for p in plugins]
        node.children.append(Check(
            name="Unity plugins", status=Status.WARN,
            detail=(f"{len(plugins)}/{unity} Unity games have a plugin (in <program>_Data\\Plugins or beside "
                    "the program) that needs a DLL that isn't there. Unity loads plugins while the game runs, "
                    f"so it may stop or carry on without it: {_some(rows, 5)}"),
            fix=(f"Put each DLL back beside its plugin (e.g. in {plugins[0].path.parent}), from the game's own "
                 "install; antivirus quarantine is a common cause, especially of steam_api.dll"),
        ))
    if uninstallers:
        first = uninstallers[0]
        node.children.append(Check(
            name="Uninstaller", status=Status.WARN,
            detail=(f"{len(uninstallers)} game(s) start an uninstaller as their Application: "
                    + _some([f"{p.game} ({p.path.name})" for p in uninstallers], 5)),
            fix=f"Point Application under [{first.game}] in {first.ini} at the game's own program",
        ))
    if absent:
        node.children.append(Check(
            name="Programs not found", status=Status.INFO,
            detail=(f"{len(absent)} program(s) aren't there, so PCLauncher stops with \"Cannot find this "
                    f"...\" before they start: {_some([f'{where(p)} ({p.path})' for p in absent], 3)}"),
            fix=f"Fix the path in each game's module INI (e.g. {absent[0].key} under [{absent[0].game}] in {absent[0].ini})",
        ))

    notes = []
    if total and not any(c.status in (Status.FAIL, Status.WARN) for c in node.children):
        notes.append(f"{total} game(s) OK")
    elif total:
        notes.append(f"{total} game(s) read")
    if other:
        notes.append(f"{other} start through Steam, a URL or a script (no import table to read)")
    if on_disc:
        notes.append(f"{on_disc} program(s) are on a disc image PCLauncher mounts first (not read)")
    if search is None:
        notes.append("no Windows folder (SystemRoot), so DLLs weren't looked for")
    if uncheckable:
        notes.append("some paths use Windows drive letters; can't check them on this OS")
    if not total and not node.children and not other and not on_disc:
        node.status = Status.INFO
        notes.append("no programs to read")
    node.detail = "; ".join(notes)
    if node.children:
        node.status = _worst(c.status for c in node.children)
    return node


def check_pc_game_programs(config: Config) -> Check:
    """Will each PCLauncher game's program start?  FAIL when it needs a DLL
    that isn't there.

    For every game on a Main Menu wheel that launches with PCLauncher, the
    programs the module starts (``Application``, ``PreLaunch``, ``PostLaunch``,
    ``PostExit``) are read the way the module reads them, key by key
    (:meth:`_RomLookup.module_setting`: ``<System>\\<game>.ini``, then
    ``<System>.ini``, then ``PCLauncher.ini``; a relative path starts from the
    RocketLauncher folder).  Each program's import table is read, and each DLL
    it names is looked for where Windows' loader looks (:class:`_DllSearch`),
    following the DLLs of the game's own folders to theirs:

    * an ``Application`` its ``WorkingFolder`` doesn't hold is a FAIL:
      RocketLauncher starts it by its file name inside that folder, and
      AutoHotkey stops the module with "Failed attempt to launch program or
      document" (a copy found by its bare name in the RocketLauncher folder,
      Windows' folders or ``PATH`` would start instead, so that isn't flagged);
    * an ``Application`` whose ``WorkingFolder`` holds another file of the
      same name is a WARN: that copy is the one RocketLauncher starts (a game
      that ships its own copy of the engine), so it is the one read below;
    * a DLL that is nowhere is a FAIL: Windows ends the program at once
      (0xC0000135) with a "System Error" box, which can open behind the
      frontend;
    * a DLL beside the program built for the other bitness is a FAIL (0xC000007B);
    * a Unity game's plugin (``<program>_Data\\Plugins``) that needs a missing
      DLL is a WARN: the game loads plugins while running, so the import
      table can't tell whether it stops;
    * an ``Application`` that is an uninstaller (``unins*.exe``) is a WARN.

    URLs, Steam (``SteamID``, ``steam://``) and scripts (``.ahk``, ``.bat``,
    which have no import table) are skipped, and so is a program on a
    ``DiscImage`` that isn't there until PCLauncher mounts it (a bare file
    name, or a drive that can't be listed now).  DLLs a program loads only while
    running (delay-loaded, or with ``LoadLibrary``) can't be seen.  Wheels
    switched off on the Main Menu are capped at INFO.  Diagnosis only.
    """
    name = "PC game programs"
    if not config.hyperspin_dir or not Path(config.hyperspin_dir).is_dir():
        return Check(name=name, status=Status.INFO, detail="hyperspin_dir not configured; skipping")
    if not config.rocketlauncher_dir:
        return Check(name=name, status=Status.INFO, detail="rocketlauncher_dir not configured; skipping")

    from .rocketlauncher import SKIP_GENERATE_CONFIG

    mm_path = Path(config.hyperspin_dir) / "Databases" / "Main Menu" / "Main Menu.xml"
    look = _RomLookup(Path(config.rocketlauncher_dir))
    windows = _windows_dir()
    search = _DllSearch(look, windows) if windows is not None else None
    hidden = _hidden_main_menu_wheels(mm_path)
    parent = Check(name=name, status=Status.OK)
    for system in _main_menu_wheels(mm_path):
        if system in SKIP_GENERATE_CONFIG:
            continue
        node = _wheel_pc_programs(system, look, config.databases_dir, search)
        if node is None:
            continue
        if system in hidden:
            node.name = f"{system} (hidden on the Main Menu)"
            _cap_at_info(node)
        parent.children.append(node)
    if not parent.children:
        return Check(name=name, status=Status.INFO, detail="no PCLauncher systems")
    parent.status = _worst(c.status for c in parent.children)
    return parent


# ─── Emulator programs ───────────────────────────────────────────────────────
#
# The same missing-DLL failure for the emulators RocketLauncher starts
# (Emu_Path): an emulator built with an older Visual C++ or DirectX needs that
# runtime installed, and a newer Visual C++ runtime doesn't replace an older
# one.  Every game on the wheel then stops at Windows' "System Error ... was
# not found" box.

# Modules that never start their emulator section's Emu_Path (it names a
# placeholder; the module starts each game's own program).
_EMU_PATH_UNUSED_MODULES = (_PCLAUNCHER_MODULE, "casual games.ahk")

# DLL name prefix -> the Microsoft download it comes with.
_VC_RUNTIME_YEARS = {"71": "2003", "80": "2005", "90": "2008", "100": "2010", "110": "2012",
                     "120": "2013", "140": "2015-2022"}


def _runtime_of(dll: str, bits: int) -> str:
    """The package that installs *dll*, for a *bits*-bit program ("" when not
    a known runtime)."""
    import re

    low = dll.lower()
    arch = "x86" if bits == 32 else "x64"
    m = re.match(r"(?:msvc[rp]|mfcm?|vcomp|vcruntime|concrt|atl)(\d{2,3})", low)
    if m and m.group(1) in _VC_RUNTIME_YEARS:
        return f"Microsoft Visual C++ {_VC_RUNTIME_YEARS[m.group(1)]} Redistributable ({arch})"
    # The June 2010 DirectX runtime's D3DX, compiler 33-43, XInput 1.1-1.3 and
    # XAudio 2.0-2.7 (later ones, such as d3dcompiler_47 and xinput1_4, are Windows' own).
    if re.match(r"(?:d3dx9_|d3dx10_|d3dx11_|d3dcompiler_(?:3\d|4[0-3])\.|xinput1_[123]\.|x3daudio1_|"
                r"xaudio2_[0-7]\.|xactengine)", low):
        return "the DirectX End-User Runtime (June 2010)"
    if low == "openal32.dll":
        return "OpenAL"
    if low == "xlive.dll":
        return "Games for Windows Live"
    return ""


def check_emulator_programs(config: Config) -> Check:
    """Will each emulator RocketLauncher starts run?  FAIL when its program
    needs a DLL that isn't there, or one of the other bitness.

    For every Main Menu wheel, the emulators its games launch with (the
    wheel's ``Default_Emulator`` and the ``Emulator=`` / ``System=`` overrides
    in its ``Games.ini``) are followed to the ``Emu_Path`` RocketLauncher reads
    (:meth:`_RomLookup.game_source`, relative to the RocketLauncher folder).  Each
    program is read once, the way :func:`check_pc_game_programs` reads a PC
    game's (:class:`_DllSearch`), and a FAIL names the wheels that use it and,
    for a known runtime, the package that installs the DLL.  Emulators whose
    program is missing are left to the wheel and ROM checks; PCLauncher and
    Casual Games never start their ``Emu_Path``.  An emulator only hidden
    wheels use is capped at INFO.  DLLs an emulator loads later (RetroArch's
    cores, plugins) aren't read.  Diagnosis only.
    """
    name = "Emulator programs"
    if not config.hyperspin_dir or not Path(config.hyperspin_dir).is_dir():
        return Check(name=name, status=Status.INFO, detail="hyperspin_dir not configured; skipping")
    if not config.rocketlauncher_dir:
        return Check(name=name, status=Status.INFO, detail="rocketlauncher_dir not configured; skipping")
    windows = _windows_dir()
    if windows is None:
        return Check(name=name, status=Status.INFO,
                     detail="no Windows folder (SystemRoot), so DLLs can't be looked for")

    from .rocketlauncher import SKIP_GENERATE_CONFIG

    mm_path = Path(config.hyperspin_dir) / "Databases" / "Main Menu" / "Main Menu.xml"
    look = _RomLookup(Path(config.rocketlauncher_dir))
    search = _DllSearch(look, windows)
    hidden = _hidden_main_menu_wheels(mm_path)
    # program (normcase) -> (program, emulator, settings section, wheels in Main Menu order)
    found: dict[str, tuple[Path, str, str, list[str]]] = {}
    uncheckable = False
    for system in _main_menu_wheels(mm_path):
        if system in SKIP_GENERATE_CONFIG:
            continue
        # The source each game on the wheel launches through: its Games.ini
        # Emulator=/System= override, else the wheel's Default_Emulator.  An
        # override whose game is no longer on the wheel, and a default every
        # game overrides, never start, so neither is read.
        games, _raw = _wheel_games(system, config.databases_dir)
        overrides = look.game_overrides(system)
        for game in games:
            src, _other = look.game_source(system, game, overrides)
            if src is None or src.stops or not src.emu_path:
                continue
            module = look.module_file(src)
            if module is not None and module.name.lower() in _EMU_PATH_UNUSED_MODULES:
                continue
            program = _resolve_rom_path(src.emu_path, look.rl_dir)
            if program is None:
                uncheckable = True
                continue
            if not look.exists(program):
                continue  # "emulator not found": the wheel and ROM checks say so
            key = os.path.normcase(str(program))
            entry = found.setdefault(key, (program, src.emulator, src.emu_where, []))
            if system not in entry[3]:
                entry[3].append(system)

    parent = Check(name=name, status=Status.OK)
    read = 0
    for program, emulator, where, wheels in found.values():
        image = search.image(program)
        if image is None:
            continue  # a script or launcher with no import table
        read += 1
        prog = _PcProgram(emulator, "Emu_Path", program, None, bits=image.bits)
        search.check(prog, image)
        if not prog.missing and not prog.wrong_bits:
            continue
        shown = [w for w in wheels if w not in hidden]
        problems = []
        if prog.missing:
            problems.append(f"needs {', '.join(prog.missing)}, which isn't there (0xC0000135)")
        if prog.wrong_bits:
            problems.append(f"is {image.bits}-bit, but {', '.join(prog.wrong_bits)} (0xC000007B)")
        runtimes = []
        for dll in prog.missing:
            runtime = _runtime_of(dll.split(" ", 1)[0], image.bits)
            if runtime and runtime not in runtimes:
                runtimes.append(runtime)
        step = (f"Install {' and '.join(runtimes)}" if runtimes
                else f"Put the missing DLL in {program.parent}, from the emulator's own download")
        node = Check(
            name=emulator if shown else f"{emulator} (only wheels hidden on the Main Menu)",
            status=Status.FAIL,
            detail=(f"{program.name} {'; and '.join(problems)}, so Windows stops it with a \"System Error\" "
                    f"box and none of its games start. Used by {_some(shown or wheels, 4)} ({where})"),
            fix=(f"{step}. Newer Visual C++ runtimes don't replace older ones: see "
                 "docs/windows-10-migration.md, \"Restore cabinet dependencies\""),
        )
        if not shown:
            _cap_at_info(node)
        parent.children.append(node)

    notes = []
    if not read:
        notes.append("no emulator programs to read")
        parent.status = Status.INFO
    elif not parent.children:
        notes.append(f"{read} emulator program(s) OK")
    else:
        notes.append(f"{len(parent.children)} of {read} emulator program(s) can't start")
        parent.status = _worst(c.status for c in parent.children)
    if uncheckable:
        notes.append("some Emu_Paths use Windows drive letters; can't check them on this OS")
    parent.detail = "; ".join(notes)
    return parent


# ─── Casual Games (PopCap / Big Fish Games) ──────────────────────────────────
#
# RocketLauncher's Casual Games module starts each game's own .exe: gamePath
# under [<romName>] in its module INIs, else <romPath>\<romName>.exe, else
# <romPath>\<romName>\<romName>.exe, with romPath and romName as RocketLauncher's
# ROM search left them.

_CASUAL_GAMES_MODULE = "casual games.ahk"

# Extensions the module refuses before it looks for the program
# (StringUtils.Contains(romExtension, "\.zip|\.7z|\.rar"), ignoring case).
_CASUAL_ARCHIVES = ("zip", "7z", "rar")


@dataclass
class _CasualGame:
    """One game's outcome in :func:`_casual_program`, kept for the report."""
    name: str
    outcome: str        # "ok", "fallback", "lost" or "unknown"
    game_path: str      # gamePath as written ("" = not set)
    ini: Optional[Path]  # the module INI it came from
    full: Optional[Path]  # gamePath as a full path
    module: Path


def _casual_program(
    look: _RomLookup, module: Path, system: str, game: str, rom_name: str, rom_dir: Optional[Path],
) -> _CasualGame:
    """What the Casual Games module (v2.0.x) does with one game.

    It reads gamePath under ``[<romName>]`` (:meth:`_RomLookup.module_setting`;
    a relative path starts from the RocketLauncher folder, as ``GetFullName``
    resolves it).  When that file is missing it tries
    ``<romPath>\\<romName>.exe`` and ``<romPath>\\<romName>\\<romName>.exe`` (its
    middle try, ``<romPath>\\`` + the first one's full path, can't name a real
    file).  The outcome is ``"ok"`` (gamePath is there), ``"fallback"`` (a
    fallback is), ``"lost"`` (nothing is: "Could not locate …") or
    ``"unknown"`` (gamePath can't be checked on this OS)."""
    value, ini = look.module_setting(module, system, game, [rom_name], "gamePath")
    full = _resolve_rom_path(value, look.rl_dir) if value else None
    if value and full is None:
        outcome = "unknown"
    elif full is not None and look.exists(full):
        outcome = "ok"
    elif rom_dir is not None and any(
        look.exists(p) for p in (rom_dir / f"{rom_name}.exe", rom_dir / rom_name / f"{rom_name}.exe")
    ):
        outcome = "fallback"
    else:
        outcome = "lost"
    return _CasualGame(game, outcome, value, ini, full, module)


def _is_casual_module(path: Optional[Path]) -> bool:
    return path is not None and path.name.lower() == _CASUAL_GAMES_MODULE


def _wheel_casual_games(system: str, look: _RomLookup, databases_dir: Path) -> Optional[Check]:
    """One wheel's node for :func:`check_casual_games`; None when none of its
    games starts through the Casual Games module."""

    def casual(src: Optional[_RomSource]) -> bool:
        return src is not None and not src.stops and _is_casual_module(look.module_file(src))

    overrides = look.game_overrides(system)
    own = look.source(system)
    if not casual(own) and not any(
        casual(look.source(other, emu) if other and other.lower() != system.lower()
               else look.source(system, emu) or own)
        for emu, other in overrides.values()
    ):
        return None

    games, raw = _wheel_games(system, databases_dir)
    node = Check(name=system, status=Status.OK)
    checked = unfound = 0
    uncheckable = False
    trapped: list[tuple[str, _RomPick, list[str]]] = []  # (game, RL's pick, extensions)
    archives: list[tuple[str, _RomPick]] = []
    lost: list[_CasualGame] = []
    stale: list[_CasualGame] = []
    for name in games:
        src, _other = look.game_source(system, name, overrides)
        if src is None or src.stops:
            continue  # RL stops before any module runs (the ROM paths check)
        rl_name = raw.get(name, name)  # RL gets the XML name exactly as written
        module = look.module_file(src, rl_name)
        if not _is_casual_module(module):
            continue
        if not src.checkable():
            uncheckable = True
            continue
        picked = look.pick(src, rl_name)
        if picked is None:
            if not look.skips_rom_check(src.system):
                unfound += 1  # "Cannot find Rom": the ROM paths check reports it
                continue
            # Under Skipchecks RL carries on with romPath set to the whole
            # Rom_Path, which names a folder only when it holds one.
            only = [f for _el, f in src.folders]
            result = _casual_program(look, module, src.system, rl_name, rl_name,
                                     only[0] if len(only) == 1 else None)
        else:
            # The module refuses an archive before it looks for the program.
            refused = picked.ext.lower().startswith(_CASUAL_ARCHIVES)
            if refused and not picked.by_ext:
                checked += 1
                archives.append((name, picked))
                continue
            result = None if refused else _casual_program(
                look, module, src.system, rl_name, picked.rom_name, picked.rom_dir)
            if result is None or (picked.by_ext and result.outcome == "lost"):
                # RL took another file in the game's folder as the game.  Found
                # by its own name (a <game>.txt placeholder), would it start?
                trapped.append((name, picked, src.exts))
                result = _casual_program(look, module, src.system, rl_name, rl_name, picked.folder)
        checked += 1
        if result.outcome == "unknown":
            uncheckable = True
        elif result.outcome == "lost":
            lost.append(result)
        elif result.outcome == "fallback" and result.game_path:
            stale.append(result)

    rom_path = own.folders[0][1] if own is not None and len(own.folders) == 1 else None
    each_game = (rom_path or Path("<Rom_Path>")) / "<game>"
    if trapped:
        first, pick, _exts = trapped[0]
        took = ", ".join(f"{g}: {p.rom_name}.{p.ext}" for g, p, _e in trapped[:3])
        more = f" and {len(trapped) - 3} more" if len(trapped) > 3 else ""
        # A placeholder only helps if RL reaches it before the stray file:
        # an extension no later in Rom_Extension than any game's stray one.
        last = min(e.index(p.ext) for _g, p, e in trapped)
        usable = [x for x in trapped[0][2][:last + 1] if not x.lower().startswith(_CASUAL_ARCHIVES)]
        ext = "txt" if "txt" in usable else (usable[0] if usable else "")
        steps = []
        if ext:
            steps.append(f"add an empty {pick.folder / f'<game>.{ext}'} for each (e.g. {first}.{ext}), "
                         "so RocketLauncher finds the game by its own name")
        if look.skips_rom_check(system):
            steps.append("set Rom_Match_Extension=false under [Settings] in "
                         f"{look.settings_dir / system / 'RocketLauncher.ini'}")
        if not steps:
            steps.append(f"move {pick.rom_name}.{pick.ext} out of {pick.rom_dir}")
        node.children.append(Check(
            name="ROM search", status=Status.WARN,
            detail=(f"{len(trapped)}/{checked} games won't start: RocketLauncher takes another file in "
                    f"the game's folder as the game (Rom_Match_Extension), and the module can't start "
                    f"that ({took}{more})"),
            fix=steps[0][0].upper() + steps[0][1:] + "".join(f"; or {s}" for s in steps[1:]),
        ))
    if archives:
        names = [f"{g}.{p.ext}" for g, p in archives]
        node.children.append(Check(
            name="Archives", status=Status.WARN,
            detail=(f"{len(archives)}/{checked} games are found as archives, which the module refuses "
                    f"(\"Compressed games are not supported\"): {_some(names, 5)}"),
            fix=(f"Extract each game into its own folder ({each_game}) and move its archive out of "
                 "Rom_Path (RocketLauncher tries 7z_Extensions before Rom_Extension)"),
        ))
    if lost:
        with_path = [g for g in lost if g.game_path]
        if with_path:
            g = with_path[0]
            step = (f"Fix gamePath under each game's section in {g.ini} (a relative path starts from "
                    f"the RocketLauncher folder: [{g.name}] gamePath={g.game_path} is {g.full}, "
                    "which doesn't exist)")
        else:
            step = (f"Set gamePath=<the game's .exe> under [<game>] in "
                    f"{lost[0].module.parent / (system + '.ini')}")
        node.children.append(Check(
            name="Programs", status=Status.WARN,
            detail=(f"{len(lost)}/{checked} games won't start: no program at their gamePath or in "
                    f"Rom_Path (\"Could not locate …\"): {_some([g.name for g in lost], 5)}"),
            fix=f"{step}; or name each program {each_game / '<game>.exe'}",
        ))
    if stale:
        g = stale[0]
        node.children.append(Check(
            name="gamePath", status=Status.INFO,
            detail=(f"{len(stale)}/{checked} games' gamePath points at a missing file, so the module "
                    f"starts the copy it finds in Rom_Path: {_some([s.name for s in stale], 5)}"),
            fix=(f"Correct or remove gamePath under those games' sections in {g.ini} "
                 f"(e.g. [{g.name}] gamePath={g.game_path} is {g.full})"),
        ))

    notes = []
    if not any(c.status == Status.WARN for c in node.children) and checked:
        notes.append(f"{checked} games OK")
    if unfound:
        notes.append(f"{unfound} not found by RocketLauncher (see ROM paths)")
    if uncheckable:
        notes.append("some paths use Windows drive letters; can't check them on this OS")
    node.detail = "; ".join(notes)
    node.status = _worst([c.status for c in node.children])
    return node


def check_casual_games(config: Config) -> Check:
    """Will RocketLauncher's Casual Games module find each game's program?

    The module (``Modules\\Casual Games\\Casual Games.ahk``, for PopCap and Big
    Fish Games wheels) starts each game's own ``.exe``, found through its
    ``gamePath`` setting or the game's ``Rom_Path`` folder, and stops with
    "Could not locate "<name>" in your Rom Path or in the GamePath" when
    neither holds it.  Every check before this one passes such a game: its
    ROM (an empty ``<game>.txt`` or the ``.exe``) is found.  For every game on a
    Main Menu wheel that launches with that module this follows RocketLauncher
    the way the PC games check follows PCLauncher:

    * the ROM search, in RocketLauncher's own order
      (:meth:`_RomLookup.pick`), since the module looks the program up under
      the ``romName`` it leaves.  With ``Rom_Match_Extension`` on, a game with
      no file named after it gets any file of a listed extension from its
      folder (a ``license.txt``), and the module then looks for
      ``license.exe``: a WARN, fixed by an empty ``<game>.txt`` placeholder.
      An archive is refused outright ("Compressed games are not supported");
    * ``gamePath`` (:meth:`_RomLookup.module_setting`: the game's own
      ``<System>\\<game>.ini``, then ``<System>.ini``, then ``Casual Games.ini``),
      relative to the RocketLauncher folder, then the two ``Rom_Path``
      fallbacks.  No program anywhere is a WARN listing the games; a
      ``gamePath`` that is missing while a fallback copy starts is INFO.

    Wheels switched off on the Main Menu are capped at INFO.  Diagnosis only:
    each fix line names the INI section and key, or the placeholder to add.
    """
    name = "Casual Games"
    if not config.hyperspin_dir or not Path(config.hyperspin_dir).is_dir():
        return Check(name=name, status=Status.INFO, detail="hyperspin_dir not configured; skipping")
    if not config.rocketlauncher_dir:
        return Check(name=name, status=Status.INFO, detail="rocketlauncher_dir not configured; skipping")

    from .rocketlauncher import SKIP_GENERATE_CONFIG

    mm_path = Path(config.hyperspin_dir) / "Databases" / "Main Menu" / "Main Menu.xml"
    look = _RomLookup(Path(config.rocketlauncher_dir))
    hidden = _hidden_main_menu_wheels(mm_path)
    parent = Check(name=name, status=Status.OK)
    for system in _main_menu_wheels(mm_path):
        if system in SKIP_GENERATE_CONFIG:
            continue
        node = _wheel_casual_games(system, look, config.databases_dir)
        if node is None:
            continue
        if system in hidden:
            node.name = f"{system} (hidden on the Main Menu)"
            _cap_at_info(node)
        parent.children.append(node)
    if not parent.children:
        return Check(name=name, status=Status.INFO, detail="no Casual Games (PopCap / Big Fish Games) systems")
    parent.status = _worst(c.status for c in parent.children)
    return parent


# ─── ScummVM ──────────────────────────────────────────────────────────────────
#
# RocketLauncher's ScummVM module (v2.x) starts ``scummvm.exe [-c<list>] <target>``
# and ScummVM looks the game's folder up under ``[<target>] path=`` in its game
# list, scummvm.ini.  Every RocketLauncher check passes while that list is
# missing or still points at an old drive.

_SCUMMVM_MODULE = "scummvm.ahk"


@dataclass
class _ScummGame:
    """One wheel game as the ScummVM module starts it."""
    name: str                 # database name
    target: str               # the [section] looked up in the game list
    fallback: Optional[Path]  # LaunchMode=ParseIni's <romPath>\<romName>, when that exists


def _scummvm_game_list(
    look: _RomLookup, module: Path, system: str, game: str,
) -> tuple[Optional[Path], str, Optional[Path]]:
    """``(file, where, ini)``: the scummvm.ini the ScummVM module reads for
    *game*, where that comes from (for display), and the module INI that sets
    ``CustomConfig`` (None when none does).

    ``CustomConfig`` under ``[Settings]`` (:meth:`_RomLookup.module_setting`),
    relative to the RocketLauncher folder as ``GetFullName`` resolves it; when
    it is blank, ScummVM's own ``%APPDATA%\\ScummVM\\scummvm.ini``.  *file* is
    None when that can't be told on this OS (a drive path off Windows, no
    ``APPDATA``)."""
    value, ini = look.module_setting(module, system, game, ["Settings"], "CustomConfig")
    value = value.strip('"').strip()
    if value:
        return _resolve_rom_path(value, look.rl_dir), f"CustomConfig={value} in {ini}", ini
    appdata = os.environ.get("APPDATA", "")
    where = "no CustomConfig, so the module reads ScummVM's own list in %APPDATA%"
    return (Path(appdata) / "ScummVM" / "scummvm.ini" if appdata else None), where, None


def _wheel_scummvm(system: str, look: _RomLookup, databases_dir: Path, roms_dir: str) -> Optional[Check]:
    """One wheel's node for :func:`check_scummvm_game_list`; None when none of
    its games starts through the ScummVM module."""
    import re

    def scummvm(src: Optional[_RomSource]) -> bool:
        module = look.module_file(src) if src is not None and not src.stops else None
        return module is not None and module.name.lower() == _SCUMMVM_MODULE

    overrides = look.game_overrides(system)
    own = look.source(system)
    if not scummvm(own) and not any(
        scummvm(look.source(other, emu) if other and other.lower() != system.lower()
                else look.source(system, emu) or own)
        for emu, other in overrides.values()
    ):
        return None

    games, raw = _wheel_games(system, databases_dir)
    # game list -> (file, where, CustomConfig INI, module, emulator folder, games)
    lists: dict[str, tuple[Optional[Path], str, Optional[Path], Path, Optional[Path], list[_ScummGame]]] = {}
    unfound = 0
    for name in games:
        src, _other = look.game_source(system, name, overrides)
        if src is None or src.stops:
            continue  # RL stops before any module runs (the ROM paths check)
        rl_name = raw.get(name, name)  # RL gets the XML name exactly as written
        module = look.module_file(src, rl_name)
        if module is None or module.name.lower() != _SCUMMVM_MODULE or not look.exists(module):
            continue
        picked = look.pick(src, rl_name) if src.checkable() else None
        if picked is not None:
            rom_dir, rom_name = picked.rom_dir, picked.rom_name
        elif not src.checkable() or look.skips_rom_check(src.system):
            # Under Skipchecks RL carries on with romPath set to the whole
            # Rom_Path, which names a folder only when it holds one.
            only = [f for _el, f in src.folders]
            rom_dir, rom_name = (only[0] if len(only) == 1 else None), rl_name
        else:
            unfound += 1  # "Cannot find Rom": the ROM paths check reports it
            continue
        mode, _ini = look.module_setting(module, src.system, rl_name, [rom_name, "Settings"], "LaunchMode")
        target, _ini = look.module_setting(module, src.system, rl_name, [rom_name], "TargetName")
        target = target or rom_name
        fallback = None
        if mode.lower() == "parseini":  # the module reads path= itself
            # ScummVM section names have no spaces or parentheses, so the
            # module looks up "Some_Game__CD_" for "Some Game (CD)".
            target = re.sub(r"[ ()]", "_", target)
            if rom_dir is not None and look.exists(rom_dir / rom_name):
                fallback = rom_dir / rom_name
        file, where, ini = _scummvm_game_list(look, module, src.system, rl_name)
        program = _resolve_rom_path(src.emu_path, look.rl_dir) if src.emu_path else None
        key = os.path.normcase(str(file)) if file is not None else where
        lists.setdefault(key, (file, where, ini, module, program.parent if program else None, []))[5].append(
            _ScummGame(name, target, fallback))

    node = Check(name=system, status=Status.OK)
    total = sum(len(entry[5]) for entry in lists.values())
    checked = 0
    uncheckable = False
    listed: list[Path] = []  # game lists that are there
    for file, where, ini, module, emu_dir, items in lists.values():
        module_ini = ini or module.parent / f"{module.stem}.ini"
        if file is None:
            uncheckable = True
            continue
        if not look.exists(file):
            beside = emu_dir / "scummvm.ini" if emu_dir is not None else None
            if beside is not None and look.exists(beside):
                try:
                    rel = os.path.relpath(beside, look.rl_dir)
                except ValueError:  # another drive
                    rel = str(beside)
                step = f"Set CustomConfig={rel} under [Settings] in {module_ini} (the game list beside the emulator)"
            elif ini is None:
                step = (f"Set CustomConfig=<your scummvm.ini, relative to the RocketLauncher folder> under "
                        f"[Settings] in {module_ini}, or start ScummVM once so it writes {file}")
            else:
                step = f"Point CustomConfig in {module_ini} at your scummvm.ini (relative to the RocketLauncher folder)"
            node.children.append(Check(
                name="Game list", status=Status.WARN,
                detail=f"{len(items)}/{total} games won't start (\"Cannot find {file}\"): {where}",
                fix=step,
            ))
            continue
        listed.append(file)
        try:
            _read_windows_text(file)
        except OSError as e:
            node.children.append(Check(name="Game list", status=Status.INFO, detail=f"{file} unreadable: {e}"))
            continue
        data = _read_rl_ini(file)
        no_section: list[_ScummGame] = []
        no_folder: list[tuple[_ScummGame, str, Optional[Path]]] = []  # (game, path=, folder)
        fell_back: list[_ScummGame] = []
        for g in items:
            section = data.get(g.target.lower())
            value = (section or {}).get("path", "")  # ScummVM reads it as written, quotes and all
            # A relative path= starts from the emulator's folder, where RL runs ScummVM.
            folder = _setting_folder(value, emu_dir, False) if value else None
            if value and folder is None:
                uncheckable = True
                continue
            checked += 1
            if folder is not None and look.exists(folder):
                continue
            if g.fallback is not None:
                fell_back.append(g)
            elif section is None:
                no_section.append(g)
            else:
                no_folder.append((g, value, folder))
        if no_section:
            names = [g.name if g.target == g.name else f"{g.name} [{g.target}]" for g in no_section]
            node.children.append(Check(
                name="Targets", status=Status.WARN,
                detail=(f"{len(no_section)}/{len(items)} games have no section in {file}, so ScummVM "
                        f"doesn't know where their files are: {_some(names, 5)}"),
                fix=(f"Add the games in ScummVM (Add Game, with this game list), then name each one's target: "
                     f"TargetName=<ScummVM target> under [<game>] in {module_ini}"),
            ))
        if no_folder:
            rows = [f"{g.name}: {value or 'no path='}" for g, value, _f in no_folder]
            example = next((
                f" (e.g. [{g.target}] path={new})" for g, value, f in no_folder if value and f is not None
                for new in [_rebased_setting(value, f, roms_dir, False)] if new
            ), "")
            node.children.append(Check(
                name="Game folders", status=Status.WARN,
                detail=(f"{len(no_folder)}/{len(items)} games won't start: their path= in {file} is "
                        f"missing or names a folder that doesn't exist: {_some(rows, 3)}"),
                fix=(f"With ScummVM closed (it rewrites {file.name} when it exits), point path= under each "
                     f"game's section at its folder{example}"),
            ))
        if fell_back:
            node.children.append(Check(
                name="ParseIni", status=Status.INFO,
                detail=(f"{len(fell_back)}/{len(items)} games have no folder at their path= in {file}, so the "
                        f"module sends their Rom_Path folder instead: {_some([g.name for g in fell_back], 5)}"),
            ))

    notes = []
    if checked and not any(c.status == Status.WARN for c in node.children):
        notes.append(f"{checked} games OK")
    if len(listed) == 1:
        notes.append(f"game list: {listed[0]}")
    if unfound:
        notes.append(f"{unfound} not found by RocketLauncher (see ROM paths)")
    if uncheckable:
        notes.append("some paths use Windows drive letters or %APPDATA%; can't check them on this OS")
    node.detail = "; ".join(notes)
    node.status = _worst([c.status for c in node.children])
    return node


# RocketLauncher's Pause menu, in the order Pause.ahk lists it when Pause.ini
# has no Main_Menu_Items.
_RL_PAUSE_MENU_ITEMS = ("Controller|Change Disc|Save State|Load State|HighScore|Artwork|Guides|"
                        "Manuals|Videos|Sound|Statistics|Moves List|History|Settings|Shutdown")
# The words RocketLauncher's MultiGame and Change Disc look for in a game's
# name, in its own order.
_RL_DISC_WORDS = ("Disc", "Disk", "Cart", "Tape", "Cassette", "Part", "Side")


def check_pause_menu(config: Config) -> Check:
    """RocketLauncher Pause menu items that do the wrong thing when picked.

    * **Change Disc that does nothing.**  Pause offers Change Disc for a game
      whose database name has ``(Disc``, ``(Disk``, ``(Cart``, ``(Tape``,
      ``(Cassette``, ``(Part`` or ``(Side`` in it (RocketLauncher's own test,
      capitals as written) when it finds two or more files named like the
      game up to that word, with the extension of the file it starts (the
      ``Rom_Path`` folders and that file's folder are looked in).  Picking one runs
      the module's ``MultiGame:`` step, and RocketLauncher adds an empty one
      to a module that has none: the menu lists the discs and picking one
      does nothing, with no error.  A WARN per wheel when such a game's
      module has no ``MultiGame:`` label while its Change Disc item is on:
      ``Pause_Enabled`` (``RocketLauncher.ini``), ``ChangeDisc_Menu_Enabled``
      and ``Change Disc`` in ``Main_Menu_Items`` (``Pause.ini``), each the
      system's own file unless ``use_global``, then the ``Global`` one.
    * **Load State keys that save.**  Without ``LoadStateSlot<N>:`` labels in
      the module, Pause sends the emulator's ``Pause_Load_State_Keys`` (one
      ``|`` entry per slot; its section from the system's own
      ``Emulators.ini`` first, then ``Global Emulators.ini``).  A load slot
      whose keys are also a save slot's (``Pause_Save_State_Keys``) saves
      over the slot: a WARN per section a wheel's ``Default_Emulator`` or
      ``Games.ini`` uses, INFO when Pause's Load State is off on those wheels.

    Main Menu wheels only, ``Games.ini`` ``Emulator=`` and ``System=``
    followed; findings that only reach wheels hidden on the Main Menu are
    INFO.  Diagnosis only: each fix names the INI and key.
    """
    import re

    from ._ahk import iter_ahk_code_lines
    from .rocketlauncher import SKIP_GENERATE_CONFIG

    name = "Pause menu"
    if not config.hyperspin_dir or not Path(config.hyperspin_dir).is_dir():
        return Check(name=name, status=Status.INFO, detail="hyperspin_dir not configured; skipping")
    if not config.rocketlauncher_dir or not Path(config.rocketlauncher_dir).is_dir():
        return Check(name=name, status=Status.INFO, detail="rocketlauncher_dir not configured; skipping")

    look = _RomLookup(Path(config.rocketlauncher_dir))
    mm_path = Path(config.hyperspin_dir) / "Databases" / "Main Menu" / "Main Menu.xml"
    hidden = _hidden_main_menu_wheels(mm_path)
    wheels = [w for w in _main_menu_wheels(mm_path) if w not in SKIP_GENERATE_CONFIG]
    words = "|".join(_RL_DISC_WORDS)
    candidate = re.compile(rf"\((?:{words})")  # RocketLauncher's mgValidTypes: capitals count
    disc_part = re.compile(rf"\s\((?:{words})\s[^/]*", re.I)
    label = re.compile(r"([^\s,:`]+):")

    modules: dict[str, Optional[set]] = {}
    shown: dict[tuple[str, str], bool] = {}

    def module_labels(module: Path) -> Optional[set]:
        """The module's labels, lower-cased; None when it can't be read."""
        key = os.path.normcase(str(module))
        if key not in modules:
            try:
                text = _read_windows_text(module)
            except OSError:
                modules[key] = None
            else:
                modules[key] = {m.group(1).lower() for _n, code in iter_ahk_code_lines(text)
                                for m in [label.fullmatch(code.strip())] if m}
        return modules[key]

    def item_on(system: str, item: str, switch: str) -> bool:
        """Whether Pause shows *item* (lower-cased) for *system*'s games."""
        key = (system.lower(), item)
        if key not in shown:
            items = look.rl_setting(system, "main menu appearance options", "main_menu_items",
                                    _RL_PAUSE_MENU_ITEMS, file="Pause")
            shown[key] = (
                look.rl_setting(system, "pause", "pause_enabled", "false").lower() == "true"
                and look.rl_setting(system, "general options", switch, "true", file="Pause").lower() == "true"
                and item in items.lower().split("|"))
        return shown[key]

    def discs(src: _RomSource, game: str) -> int:
        """How many discs Change Disc lists for *game*: the files in its
        ``Rom_Path`` folders, and the folder it starts from, named like it up to
        its disc word, with the extension it starts with."""
        pick = look.pick(src, game)
        if pick is None or not pick.ext:
            return 0
        low = game.lower()
        word = next(f"({w.lower()}" for w in _RL_DISC_WORDS if f"({w.lower()}" in low)
        prefix = f"{disc_part.sub('', game)} {word}".lower()
        folders = [f for _el, f in src.folders if f is not None] + [pick.rom_dir]
        files: set = set()
        for folder in folders:
            lst = look.listing(folder)
            for file in (lst[0] if lst is not None else ()):
                if file.startswith(prefix) and os.path.splitext(file)[1][1:] == pick.ext.lower():
                    files.add(os.path.normcase(str(folder / file)))
        return len(files)

    # Change Disc: (settings system, module) -> (system, module, games, wheels)
    no_step: dict[tuple[str, str], tuple[str, Path, list[str], list[str]]] = {}
    # Load State: (emulator file, section) -> (file, emulator, load keys, save keys,
    # load slots that save, {wheel: Load State is on there})
    saving: dict[tuple[str, str], tuple[Path, str, list[str], list[str], list[int], dict[str, bool]]] = {}
    for wheel in wheels:
        games = _wheel_games(wheel, config.databases_dir)[0]
        overrides = look.game_overrides(wheel)
        for game in games:
            if not candidate.search(game):
                continue
            src, other = look.game_source(wheel, game, overrides)
            if src is None or src.stops or not src.emu_where:
                continue
            system = other or wheel
            module = look.module_file(src, game)
            defined = module_labels(module) if module is not None else None
            if (defined is None or "multigame" in defined
                    or not item_on(system, "change disc", "changedisc_menu_enabled")
                    or discs(src, game) < 2):
                continue
            row = no_step.setdefault((system.lower(), os.path.normcase(str(module))), (system, module, [], []))
            row[2].append(game)
            if wheel not in row[3]:
                row[3].append(wheel)

        # The emulators the wheel's games start with: its Default_Emulator and Games.ini's picks.
        uses = {(wheel, "")}
        uses.update((other.strip() or wheel, emu.strip()) for emu, other in overrides.values()
                    if emu.strip() or other.strip())
        for system, emu in sorted(uses):
            src = look.source(system, emu)
            found = look.system(system)
            if src is None or found is None or not src.emulator or system.lower() == "pclauncher":
                continue
            ini, keys = found[0], found[2].get(src.emulator.lower())
            if keys is None:
                ini, keys = look.global_emus_ini, look.global_emus.get(src.emulator.lower())
            if keys is None:
                continue
            save = keys.get("pause_save_state_keys", "").split("|")
            load = keys.get("pause_load_state_keys", "").split("|")
            same = [i for i, k in enumerate(load, 1) if k.strip() and k in save]
            if not same:
                continue
            module = look.module_file(src)
            defined = module_labels(module) if module is not None else None
            if defined is not None and any(re.fullmatch(r"loadstateslot\d+", lb) for lb in defined):
                continue  # Pause runs the module's own load steps, not the keys
            row = saving.setdefault((os.path.normcase(str(ini)), src.emulator.lower()),
                                    (ini, src.emulator, load, save, same, {}))
            on = item_on(system, "load state", "saveandload_menu_enabled")
            row[5][wheel] = row[5].get(wheel, False) or on

    parent = Check(name=name, status=Status.OK)
    for system, module, games, used_by in no_step.values():
        count = len(games)
        node = Check(
            name=f"Change Disc: {_some(used_by)}", status=Status.WARN,
            detail=(f"{count} {'entries' if count != 1 else 'entry'} for multi-disc games ({_some(games)}) "
                    f"{'offer' if count != 1 else 'offers'} Change Disc, but {module.name} has no "
                    "MultiGame step, so picking a disc does nothing"),
            fix=(f"Set ChangeDisc_Menu_Enabled=false under [General Options] in "
                 f"{look.settings_dir / system / 'Pause.ini'}, or add a MultiGame step that changes "
                 f"the disc to {module}"),
        )
        if all(w in hidden for w in used_by):
            node.name += " (hidden on the Main Menu)"
            _cap_at_info(node)
        parent.children.append(node)
    for ini, emulator, load, save, same, used_by in saving.values():
        section = _ini_section_as_written(ini, emulator.lower())
        if load == save:
            what = "Pause_Load_State_Keys is the same as Pause_Save_State_Keys"
        else:
            plural = len(same) != 1
            what = (f"load slot{'s' if plural else ''} {', '.join(str(i) for i in same)} "
                    f"{'send' if plural else 'sends'} a save slot's keys ({load[same[0] - 1]})")
        wheels_using = sorted(used_by, key=str.lower)
        node = Check(
            name=f"Load State keys: [{section}] in {ini}", status=Status.WARN,
            detail=f"{what}, so Load State saves over the slot ({_some(wheels_using)})",
            fix=(f"Under [{section}] in {ini}, set Pause_Load_State_Keys to the keys {section} "
                 "loads a state with, one entry per slot separated by |"),
        )
        if not any(on and w not in hidden for w, on in used_by.items()):
            node.status = Status.INFO
            node.detail += ("; only wheels hidden on the Main Menu use it" if any(used_by.values())
                            else "; Pause's Load State is off on those wheels")
        parent.children.append(node)

    if not parent.children:
        parent.detail = "no Change Disc without a disc step, and no Load State keys that save"
        return parent
    parent.status = _worst(c.status for c in parent.children)
    parts = []
    disc_wheels = len({w.lower() for row in no_step.values() for w in row[3]})
    if disc_wheels:
        parts.append(f"Change Disc does nothing on {disc_wheels} wheel{'s' if disc_wheels != 1 else ''}")
    if saving:
        parts.append(f"Load State saves for {len(saving)} "
                     f"emulator{'s' if len(saving) != 1 else ''}")
    parent.detail = "; ".join(parts)
    return parent


def check_scummvm_game_list(config: Config) -> Check:
    """Will ScummVM find each ScummVM wheel game that RocketLauncher starts?

    RocketLauncher's ScummVM module (``Modules\\ScummVM\\ScummVM.ahk``) reads
    ScummVM's game list from the module INI's ``[Settings] CustomConfig``
    (relative to the RocketLauncher folder), or from ScummVM's own
    ``%APPDATA%\\ScummVM\\scummvm.ini`` when that is blank, and stops every
    launch with "Cannot find …scummvm.ini" when the file isn't there.  It then
    starts ScummVM with the game's target: its ``TargetName`` in the module
    INIs, else its name, which needs a ``[<target>]`` section in that list
    whose ``path=`` is the game's folder.  After a drive change those paths
    still name the old drive, and every RocketLauncher check passes.

    For every game on a Main Menu wheel that starts with that module (module
    INIs read as :meth:`_RomLookup.module_setting` does, ``Games.ini``
    overrides followed):

    * a missing game list is a WARN naming the file and where its path came
      from;
    * a game with no section, or whose ``path=`` is missing or names no
      folder, is a WARN listing the games.  With ``LaunchMode=ParseIni`` the
      module reads ``path=`` itself (section name with spaces and parentheses
      made ``_``) and falls back to ``<Rom_Path>\\<game>``: INFO when that
      fallback is there.

    Wheels switched off on the Main Menu are capped at INFO.  Diagnosis only:
    the fix line names the INI and key.
    """
    name = "ScummVM game list"
    if not config.hyperspin_dir or not Path(config.hyperspin_dir).is_dir():
        return Check(name=name, status=Status.INFO, detail="hyperspin_dir not configured; skipping")
    if not config.rocketlauncher_dir:
        return Check(name=name, status=Status.INFO, detail="rocketlauncher_dir not configured; skipping")

    from .rocketlauncher import SKIP_GENERATE_CONFIG

    mm_path = Path(config.hyperspin_dir) / "Databases" / "Main Menu" / "Main Menu.xml"
    look = _RomLookup(Path(config.rocketlauncher_dir))
    hidden = _hidden_main_menu_wheels(mm_path)
    parent = Check(name=name, status=Status.OK)
    for system in _main_menu_wheels(mm_path):
        if system in SKIP_GENERATE_CONFIG:
            continue
        node = _wheel_scummvm(system, look, config.databases_dir, config.roms_dir)
        if node is None:
            continue
        if system in hidden:
            node.name = f"{system} (hidden on the Main Menu)"
            _cap_at_info(node)
        parent.children.append(node)
    if not parent.children:
        return Check(name=name, status=Status.INFO, detail="no wheels start games with the ScummVM module")
    parent.status = _worst(c.status for c in parent.children)
    return parent


# ─── Games.ini sections no game reads ───────────────────────────────────────
#
# RocketLauncher reads [<game>] in Settings\<System>\Games.ini only under the
# exact database name of the game being started (ignoring case).  A section
# under any other name does nothing, with no error: the game starts on the
# wheel's Default_Emulator.

# Words a section's name may add or drop and still be the game's title.
_TITLE_ARTICLES = ("the", "a", "an")


def _title_key(name: str) -> str:
    """*name* as a bare title, to tell a section meant for a game under
    another spelling: tags in brackets, case, punctuation, articles and
    ``&amp;``-style entities ignored, so ``[Fairyland Story]`` and
    ``Fairyland Story, The (1991)(SPS)(Craig)`` compare equal.  Names that
    differ in their letters (``blitz`` and ``blitz2k``, ``Dracula`` and
    ``Dracula II``) stay apart: they are as likely to be other games."""
    import html

    from .romutils import normalize

    words = normalize(html.unescape(name).replace("&", " and ")).split()
    return " ".join(w for w in words if w not in _TITLE_ARTICLES)


def _rl_section_spelling(path: Path) -> dict[str, str]:
    """``{lower-cased section: name as first written}`` of a RocketLauncher INI,
    for display; sections are found as :func:`_read_rl_ini` finds them."""
    out: dict[str, str] = {}
    try:
        text = _read_windows_text(path)
    except OSError:
        return out
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("[") and "]" in s:
            section = s[1:s.rindex("]")].strip()
            out.setdefault(section.lower(), section)
    return out


def _emulator_undefined(look: _RomLookup, system: str, emulator: str) -> bool:
    """Whether RocketLauncher finds no ``[<emulator>]`` section for *system*'s
    games, in its ``Emulators.ini`` or in ``Global Emulators.ini``, and stops
    ("Could not locate a section called [...]"), as :meth:`_RomLookup.source`
    reads them.  False when *system* has no settings."""
    found = look.system(system)
    if found is None:
        return False
    _ini, section, data = found
    low = emulator.lower()
    if low in data or low in look.global_emus:
        return False
    # The flat (HyperLaunch-era) layout keeps the emulator's keys in [Settings].
    return not (section == "settings" and data[section].get("rom_extension"))


def _wheel_games_ini(
    system: str, look: _RomLookup, databases_dir: Path, totals: dict[str, int],
) -> Optional[Check]:
    """One wheel's node for :func:`check_games_ini_sections`; None when its
    ``Games.ini`` has nothing to report.  Adds the sections it read and what
    it found to *totals*."""
    games_ini = look.settings_dir / system / "Games.ini"
    sections = _read_rl_ini(games_ini)
    if not sections:
        return None
    games, _raw = _wheel_games(system, databases_dir)
    if not games:
        return None  # no database (check_databases reports it), so nothing to compare with
    totals["sections"] = totals.get("sections", 0) + len(sections)
    totals["wheels"] = totals.get("wheels", 0) + 1
    spelled = _rl_section_spelling(games_ini)
    on_wheel = {g.lower(): g for g in games}
    own = look.system(system)
    default = own[2][own[1]].get("default_emulator", "").strip() if own is not None else ""
    # A misnamed section can only be meant for a game with no section of its own.
    bare: dict[str, str] = {}
    for low, game in on_wheel.items():
        if low not in sections:
            bare.setdefault(_title_key(game), game)
    bare.pop("", None)

    near: list[tuple[str, str]] = []  # (section, the wheel game it is probably for)
    stale: list[str] = []
    no_system: list[str] = []
    no_emulator: list[str] = []
    for low, keys in sections.items():
        shown = spelled.get(low, low)
        emulator = keys.get("emulator", "").strip()
        other = keys.get("system", "").strip()
        borrowed = other if other and other.lower() != system.lower() else ""
        if low in on_wheel:
            uses = borrowed or system
            if borrowed and look.system(borrowed) is None:
                no_system.append(f"[{shown}] System={borrowed}")
            elif emulator and _emulator_undefined(look, uses, emulator):
                # Where RocketLauncher looks for the ROM, the ROM paths check
                # already reports the stop; only report it where it doesn't.
                src = look.source(uses)
                if look.skips_rom_check(uses) or (src is not None and not src.checkable()):
                    no_emulator.append(f"[{shown}] Emulator={emulator}")
            continue
        # Only a section that would change the launch matters when misnamed.
        changes = bool(borrowed) or bool(emulator and emulator.lower() != default.lower())
        game = bare.get(_title_key(shown)) if changes else None
        if game is not None:
            near.append((shown, game))
        else:
            stale.append(shown)

    node = Check(name=system, status=Status.OK)
    if no_system:
        n = len(no_system)
        node.children.append(Check(
            name="System=", status=Status.WARN,
            detail=(f"{_counted(n, 'game')} on the wheel {'is' if n == 1 else 'are'} sent to a system with no "
                    f"RocketLauncher settings, so {'it does' if n == 1 else 'they do'}n't start: {_some(no_system)}"),
            fix=(f"In {games_ini}, set System= to a system set up in RocketLauncher "
                 "(Settings\\<System>\\Emulators.ini), or blank it"),
        ))
    if no_emulator:
        n = len(no_emulator)
        node.children.append(Check(
            name="Emulator=", status=Status.WARN,
            detail=(f"{_counted(n, 'game')} on the wheel name{'s' if n == 1 else ''} an emulator that neither "
                    "Emulators.ini nor Global Emulators.ini defines, so RocketLauncher stops (\"Could not "
                    f"locate a section called [...]\"): {_some(no_emulator)}"),
            fix=(f"In {games_ini}, set Emulator= to an emulator defined for the system, "
                 f"or add its section to {look.global_emus_ini}"),
        ))
    if near:
        node.children.append(Check(
            name="Misnamed sections", status=Status.WARN,
            detail=(f"{_counted(len(near), 'section')} named like a game on the wheel but not exactly: "
                    "RocketLauncher reads a section only under the game's database name, so the game starts "
                    f"on the wheel's Default_Emulator{f' ({default})' if default else ''} instead: "
                    + _some([f'[{s}] (game: "{g}")' for s, g in near])),
            fix=f"In {games_ini}, rename each section to the game's name exactly as the wheel's database has it",
        ))
    if stale:
        n = len(stale)
        node.children.append(Check(
            name="Sections with no game", status=Status.INFO,
            detail=(f"{_counted(n, 'section')} for no game on the wheel (games removed or renamed), so "
                    f"RocketLauncher never reads {'it' if n == 1 else 'them'}: {_some([f'[{s}]' for s in stale])}"),
            fix=(f"Remove {'it' if n == 1 else 'them'} from {games_ini} if the game{'s are' if n != 1 else ' is'} "
                 f"gone (a tidy-up: {'it changes' if n == 1 else 'they change'} nothing)"),
        ))
    for key, found in (("near", near), ("stale", stale), ("no_system", no_system), ("no_emulator", no_emulator)):
        totals[key] = totals.get(key, 0) + len(found)
    if not node.children:
        return None
    node.detail = f"{_counted(len(sections), 'section')} in {games_ini}"
    node.status = _worst(c.status for c in node.children)
    return node


def _counted(n: int, word: str) -> str:
    """``1 section``, ``2 sections``."""
    return f"{n} {word}{'' if n == 1 else 's'}"


def check_games_ini_sections(config: Config) -> Check:
    """``Games.ini`` sections RocketLauncher never reads, or that stop a game.

    RocketLauncher reads a game's ``[<game>]`` section in
    ``Settings\\<System>\\Games.ini`` (``Emulator=``, ``System=``) only under the
    game's exact database name, ignoring case.  A section under another name
    does nothing and shows no error: the game starts on the wheel's
    ``Default_Emulator``.  For every Main Menu wheel:

    * a section that matches no game, but names a game with no section of its
      own under another spelling (:func:`_title_key`: tags, case,
      punctuation and articles ignored), and would change how it starts, is
      a WARN naming the game;
    * other sections that match no game are INFO: leftovers of games removed
      or renamed, which change nothing;
    * a game whose ``System=`` names a system with no RocketLauncher settings
      is a WARN: it doesn't start;
    * a game whose ``Emulator=`` names an emulator with no section in the
      system's ``Emulators.ini`` or ``Global Emulators.ini`` is a WARN, on
      wheels where RocketLauncher doesn't look for the ROM
      (``Skipchecks``); elsewhere the ROM paths check reports it.

    Module INIs (``Modules\\<Module>\\<Module>.ini``) are not read: their game
    sections are keyed by the ROM's file name, and they also hold the module's
    own sections and sections for systems the cabinet may not have.  Wheels
    switched off on the Main Menu are capped at INFO.  Diagnosis only.
    """
    name = "Games.ini sections"
    if not config.hyperspin_dir or not Path(config.hyperspin_dir).is_dir():
        return Check(name=name, status=Status.INFO, detail="hyperspin_dir not configured; skipping")
    if not config.rocketlauncher_dir:
        return Check(name=name, status=Status.INFO, detail="rocketlauncher_dir not configured; skipping")

    from .rocketlauncher import SKIP_GENERATE_CONFIG

    mm_path = Path(config.hyperspin_dir) / "Databases" / "Main Menu" / "Main Menu.xml"
    look = _RomLookup(Path(config.rocketlauncher_dir))
    hidden = _hidden_main_menu_wheels(mm_path)
    parent = Check(name=name, status=Status.OK)
    totals: dict[str, int] = {}
    for system in _main_menu_wheels(mm_path):
        if system in SKIP_GENERATE_CONFIG:
            continue
        node = _wheel_games_ini(system, look, config.databases_dir, totals)
        if node is None:
            continue
        if system in hidden:
            node.name = f"{system} (hidden on the Main Menu)"
            _cap_at_info(node)
        parent.children.append(node)

    if not totals.get("sections"):
        parent.detail = "no game sections in the wheels' Games.ini"
        return parent
    wheels = totals["wheels"]
    whose = "wheel's" if wheels == 1 else "wheels'"
    read = f"{_counted(totals['sections'], 'section')} in {wheels} {whose} Games.ini"
    found = [f"{totals[key]} {label}" for key, label in (
        ("near", "misnamed"), ("no_system", "sent to a system with no settings"),
        ("no_emulator", "naming an undefined emulator"), ("stale", "for no game on the wheel"),
    ) if totals.get(key)]
    parent.detail = f"{read}: {'; '.join(found)}" if found else f"{read}, each for a game on its wheel"
    parent.status = _worst(c.status for c in parent.children)
    return parent


# The "games are in a subfolder" hint only looks at Rom_Path folders with at
# most this many subfolders (roms\, MultiDisc\, _Gun Games\ and the like).
_SUBFOLDER_HINT_MAX = 50


def _wheel_rom_paths(
    system: str,
    look: _RomLookup,
    databases_dir: Path,
    fix_types: Optional[Callable[[_RomSource, list[str]], str]] = None,
) -> Check:
    """One wheel's node for :func:`check_rom_paths`."""
    node = Check(name=system, status=Status.OK)
    own = look.source(system)
    if own is None:
        node.status = Status.INFO
        node.detail = "no RocketLauncher settings for this system; skipping"
        return node
    games, raw = _wheel_games(system, databases_dir)
    if not games:
        node.status = Status.INFO
        node.detail = "no games in database"
        return node

    # Group the games by where RL looks for them.  Games.ini can send a game
    # to another emulator (its Rom_Extension) or, with System=, to another
    # system's settings: RL then reads that system's Emulators.ini and
    # RocketLauncher.ini instead (Rom_Path, Skipchecks, Rom_Match_Extension),
    # so those games are reported per borrowed system.
    overrides = look.game_overrides(system)
    own_games: list[tuple[_RomSource, str]] = []
    borrowed: dict[str, list[tuple[_RomSource, str]]] = {}
    for name in games:
        src, other = look.game_source(system, name, overrides)
        if other:
            if src is not None:  # else System= names a system with no settings
                borrowed.setdefault(other.lower(), []).append((src, name))
        else:
            own_games.append((src or own, name))
    considered = len(own_games) + sum(len(v) for v in borrowed.values())

    def found(src: _RomSource, name: str) -> bool:
        return look.found(src, [name, raw[name]] if name in raw else [name])

    checked = 0
    unlooked = 0  # PCLauncher games with no extension: RL doesn't look for a file
    game_rows: list[tuple[Check, int]] = []  # rows listing games RL can't find
    uncheckable = not own.checkable()

    # 1. The wheel's own Rom_Path.  Under Skipchecks=Rom Only / Rom and Emu RL
    #    neither looks for ROMs nor stops on a missing folder, so only warn.
    skip = look.launch_settings(system)[0]
    skipping = look.skips_rom_check(system)
    rom_path_rows: list[Check] = []  # severity decided once the games are checked
    own_looked = 0  # own games RL actually looks for a file for
    if own_games:
        if not own.folders and not skipping:
            rom_path_rows.append(Check(
                name="Rom_Path", status=Status.WARN,
                detail=f"not set in {own.ini}",
                fix=f"Set Rom_Path in {own.ini} to the folder holding this wheel's games",
            ))
        for shown in own.missing_folders():
            rom_path_rows.append(Check(
                name="Rom_Path", status=Status.WARN,
                detail=f"folder not found: {shown}",
                fix=f"Fix Rom_Path in {own.ini} (old drive letter or moved folder?)",
            ))
        node.children.extend(rom_path_rows)
        if not skipping and not uncheckable:
            missing: list[tuple[str, _RomSource]] = []
            stopped: dict[tuple[str, str, str], list[str]] = {}
            for src, name in own_games:
                if src.stops:
                    stopped.setdefault((src.emulator, src.stops, src.stop_fix), []).append(name)
                elif not src.exts:
                    unlooked += 1
                    continue
                elif not found(src, name):
                    missing.append((name, src))
                checked += 1
            own_looked = checked - sum(len(v) for v in stopped.values())
            # RL only fails a launch when no Rom_Path folder holds the ROM, so
            # a Rom_Path row is a FAIL only when RL looks for games and there
            # is no folder left to look in.  A missing second folder (an
            # unplugged drive) or a wheel RL never looks up stays a WARN.
            if own_looked and not any(
                f is not None and f.is_dir() for _el, f in own.folders
            ):
                for row in rom_path_rows:
                    row.status = Status.FAIL
            if missing:
                row = _missing_games_check(missing, checked, own, games, look, fix_types)
                node.children.append(row)
                game_rows.append((row, len(missing)))
            # RL gives up on these before looking for any file.
            for (emu, why, fix), names in stopped.items():
                who = f"games use {emu}" if emu else "games"
                row = Check(
                    name="Emulator settings", status=Status.WARN,
                    detail=(f"{len(names)}/{checked} {who}: RocketLauncher stops before "
                            f"looking for them, because {why} (e.g. {names[0]})"),
                    fix=fix,
                )
                node.children.append(row)
                game_rows.append((row, len(names)))

    # 2. Games that use another system's settings (Games.ini System=).
    games_ini = look.settings_dir / system / "Games.ini"
    for entries in borrowed.values():
        src = entries[0][0]
        if not src.checkable():
            uncheckable = True
            continue
        n = len(entries)
        uses = f"{n} game{' uses' if n == 1 else 's use'} {src.system}'s settings (Games.ini System=)"
        gone = ", ".join(src.missing_folders())
        lost: list[str] = []
        stop = None  # the first of these games' sources on which RL stops early
        if not look.skips_rom_check(src.system):
            looked = 0
            for s, name in entries:
                if s.stops:
                    stop = stop or s
                    lost.append(name)
                elif not s.exts:
                    unlooked += 1
                    continue
                elif not found(s, name):
                    lost.append(name)
                looked += 1
            checked += looked
            n = looked
        if lost:
            detail = (f"{len(lost)}/{n} games that use {src.system}'s settings "
                      f"(Games.ini System=) not found (e.g. {', '.join(lost[:2])})")
            if stop is not None:
                detail += f"; RocketLauncher stops before looking, because {stop.stops}"
            elif gone:
                detail += f"; its Rom_Path folder doesn't exist: {gone}"
            elif not src.folders:
                detail += f"; Rom_Path is not set in {src.ini}"
        elif gone:
            detail = f"{uses}, whose Rom_Path folder doesn't exist: {gone}"
        else:
            continue
        fix = f"Fix Rom_Path in {src.ini}, or these games' System= in {games_ini}"
        if stop is not None:
            fix = f"{stop.stop_fix}, or change these games' System= in {games_ini}"
        row = Check(
            name=f"Games via {src.system}", status=Status.WARN, detail=detail, fix=fix,
        )
        node.children.append(row)
        if lost:
            game_rows.append((row, len(lost)))

    # Only a wheel where RL can find none of the games is a FAIL.
    if game_rows and sum(k for _row, k in game_rows) == considered:
        for row, _k in game_rows:
            row.status = Status.FAIL

    if uncheckable:
        node.detail = "Rom_Path uses Windows drive paths; can't check games on this OS"
    elif skipping:
        node.detail = f"Skipchecks={skip}: RocketLauncher doesn't look for ROM files"
    elif not game_rows and checked:
        node.detail = f"{checked} games OK"
    if unlooked and not uncheckable:
        note = (f"{unlooked} PCLauncher game{'s' if unlooked != 1 else ''} not checked: "
                "with no Rom_Extension, RocketLauncher doesn't look for a file")
        node.detail = f"{node.detail}; {note}" if node.detail else note
    node.status = _worst([c.status for c in node.children])
    return node


_EXT_WHERE_RE = re.compile(r"^\[(?P<section>[^\]]+)\] in (?P<file>.+)$")


def _known_types(system: str) -> set[str]:
    """File types SpinDoctor knows for *system* (its list, or ES-DE's), without dots."""
    return {e.lstrip(".").lower() for e in get_rom_extensions(system)}


_REPAIR_DOES_IT = " (doctor --apply does it)"


def _rom_extension_fixer(config: Config, look: _RomLookup, fixes_applied: list[str], write: bool = True):
    """For ``doctor --apply``: a function that appends file types to the
    ``Rom_Extension`` RocketLauncher reads for a group of games, and returns
    what it did ("" when it did nothing).

    Only types SpinDoctor knows for the system are added, at the end of the
    list, in the very ``[<emulator>]`` section RL reads them from, so every
    game that launches today keeps the file it launches. In
    ``Global Emulators.ini`` a type is added only when it is known for every
    system reading that section; otherwise it is left for the user. The file
    is backed up first (``backup_before_modify``) and keeps its encoding, BOM
    and line endings.

    Without *write* it changes nothing, and returns :data:`_REPAIR_DOES_IT`
    when it would.
    """
    def readers(where: str) -> list[str]:
        out = []
        for folder in sorted(p for p in look.settings_dir.iterdir() if p.is_dir()):
            src = look.source(folder.name)
            if src is not None and src.ext_where == where:
                out.append(folder.name)
        return out

    def fix(src: _RomSource, types: list[str]) -> str:
        match = _EXT_WHERE_RE.match(src.ext_where or "")
        if match is None:
            return ""
        ini, section = Path(match.group("file")), match.group("section")
        systems = [src.system]
        if os.path.normcase(str(ini)) == os.path.normcase(str(look.global_emus_ini)):
            systems = readers(src.ext_where) or systems
        addable = [t for t in types if all(t in _known_types(s) for s in systems)]
        if not addable:
            return ""
        try:
            backup = _append_rom_extensions(ini, section, addable, config, write)
        except (OSError, ValueError):
            return ""
        if not write:
            return _REPAIR_DOES_IT
        what = f"added {'|'.join(addable)} to Rom_Extension in {src.ext_where}"
        fixes_applied.append(what + (f" (backup: {backup})" if backup else ""))
        left = [t for t in types if t not in addable]
        return what[:1].upper() + what[1:] + (
            f"; {'|'.join(left)} not added: not a known type for every system using [{section}]"
            if left else "")
    return fix


def _append_rom_extensions(ini: Path, section: str, types: list[str], config: Config,
                           write: bool = True) -> Optional[Path]:
    """Append *types* to ``Rom_Extension`` in ``[section]`` of *ini*, changing
    nothing else. Raises ValueError when that key isn't there (RL wouldn't be
    reading it from here). Returns the backup, if one was made."""
    from datetime import datetime

    from ._text import read_windows_text_with_encoding, write_windows_text
    from ._utils import unique_path

    text, _enc = read_windows_text_with_encoding(ini)
    head = re.compile(rf"^[ \t]*\[{re.escape(section)}\][ \t]*\r?$", re.IGNORECASE | re.MULTILINE).search(text)
    if head is None:
        raise ValueError(f"no [{section}] in {ini}")
    nxt = re.compile(r"^[ \t]*\[", re.MULTILINE).search(text, head.end())
    end = nxt.start() if nxt else len(text)
    key = re.compile(r"^([ \t]*Rom_Extension[ \t]*=[ \t]*)([^\r\n]*?)([ \t]*)\r?$",
                     re.IGNORECASE | re.MULTILINE).search(text, head.end(), end)
    if key is None:
        raise ValueError(f"no Rom_Extension in [{section}] of {ini}")
    have = [t.strip() for t in key.group(2).split("|") if t.strip()]
    new = [t for t in types if t.lower() not in {h.lower() for h in have}]
    if not new or not write:
        return None
    value = "|".join(have + new)
    backup = None
    if getattr(config, "backup_before_modify", True):
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        folder = Path(config.backup_dir) / "RocketLauncher" / ini.parent.name if config.backup_dir else ini.parent
        folder.mkdir(parents=True, exist_ok=True)
        backup = unique_path(folder / f"{ini.name}.{stamp}.bak")
        shutil.copy2(ini, backup)
    write_windows_text(ini, text[:key.start(2)] + value + text[key.end(2):])
    return backup


def _missing_games_check(
    missing: list[tuple[str, _RomSource]],
    checked: int,
    own: _RomSource,
    games: list[str],
    look: _RomLookup,
    fix_types: Optional[Callable[[_RomSource, list[str]], str]] = None,
) -> Check:
    """The "Games" row (WARN; the caller makes it FAIL when every game of the
    wheel is missing): how many games RL can't find, plus the likely fix."""
    names = [n for n, _src in missing]
    examples = ", ".join(names[:2])
    hints: list[str] = []

    # Subfolder hint: most missing games sit in ONE subfolder of a Rom_Path
    # element (e.g. Sega Dreamcast\roms, Sony Playstation\MultiDisc).
    game_dirs = {g.lower() for g in games}
    wanted = [
        (n.lower(), [f"{n.lower()}.{ext}" if ext else n.lower() for ext in src.exts])
        for n, src in missing
    ]
    best: Optional[tuple[Path, Path]] = None  # (Rom_Path folder, its subfolder)
    for _el, folder in own.folders:
        lst = look.listing(folder) if folder is not None else None
        if lst is None or best is not None:
            continue
        # Skip <name>\<name>.ext game folders.  A folder with many other
        # subfolders is a per-game layout, not one ROM folder holding most
        # of the games, and scanning them all is slow on a cabinet's HDD.
        candidates = [real for low, real in lst[1].items() if low not in game_dirs]
        if len(candidates) > _SUBFOLDER_HINT_MAX:
            continue
        for real in candidates:
            sub = folder / real
            hits = sum(1 for n, w in wanted if look.found_in(sub, n, w))
            if hits * 2 > len(missing):
                best = (folder, sub)  # only one subfolder can hold most of them
                break
    if best is not None:
        hints.append(
            f"Move the files up into {best[0]}, or add {best[1]} to Rom_Path "
            f"in {own.ini} (separate several folders with |)"
        )

    # Extension hint: the game's file is in a Rom_Path folder, but as a type
    # Rom_Extension doesn't list (Pinball tables as .fp, X68000 disks as .dim).
    missing_low = {n.lower(): src for n, src in missing}
    other_types: dict[str, list[str]] = {}
    ext_src: Optional[_RomSource] = None
    for _el, folder in own.folders:
        lst = look.listing(folder) if folder is not None else None
        if lst is None:
            continue
        for low, real in sorted(lst[0].items()):  # the same example whatever order the disk lists them in
            stem, dot, ext = low.rpartition(".")
            src = missing_low.get(stem) if dot else None
            if src is not None and ext and ext not in src.exts:
                other_types.setdefault(ext, [])
                if real[:len(stem)] not in other_types[ext]:
                    other_types[ext].append(real[:len(stem)])
                ext_src = ext_src or src
    if other_types and ext_src is not None:
        counted = sorted(other_types.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        ext, found = counted[0]
        many = len(found) != 1
        types = [e for e, _f in counted]
        done = fix_types(ext_src, types) if fix_types is not None else ""
        hints.append(done if done and done != _REPAIR_DOES_IT else (
            f"{len(found)} of the games {'are' if many else 'is'} there as .{ext} "
            f"(e.g. {found[0]}.{ext}), which Rom_Extension doesn't list: add "
            f"{'|'.join(types)} to Rom_Extension in {ext_src.ext_where or own.ini}{done}"
        ))

    # Placeholder hint: MAME alternate names (MameRomName in the MAME module
    # INI) need an empty <name>.txt in the ROM folder for RL to find them.
    mame = look.mame_rom_names()
    alt = [(n, src) for n, src in missing if n.lower() in mame]
    if alt:
        n, src = alt[0]
        folder = next(
            (f for _el, f in src.folders if f is not None and f.is_dir()),
            src.folders[0][1] if src.folders else None,
        )
        where = f" in {folder}" if folder is not None else ""
        mapping = f"MameRomName = {mame[n.lower()]} in Modules\\MAME\\MAME.ini"
        if len(alt) == 1:
            hint = (f"{n} is a MAME alternate name ({mapping}): "
                    f"it needs an empty {n}.txt placeholder{where}")
        else:
            hint = (f"{len(alt)} games are MAME alternate names (e.g. {n}: {mapping}): "
                    f"each needs an empty <name>.txt placeholder{where}, e.g. {n}.txt")
        if "txt" not in src.exts:
            hint += " (and add txt to Rom_Extension)"
        hints.append(hint)

    if not hints:
        src = missing[0][1]
        hints.append(
            f"Check Rom_Path in {own.ini}, and Rom_Extension in {src.ext_where} "
            f"(extensions tried: {'|'.join(src.exts)})"
        )
    return Check(
        name="Games",
        status=Status.WARN,
        detail=f"{len(missing)}/{checked} games not found in Rom_Path (e.g. {examples})",
        fix="; ".join(hints),
    )


def check_rom_paths(
    config: Config, fix: bool = False, fixes_applied: Optional[list[str]] = None,
) -> Check:
    """Verify RocketLauncher can find every wheel's games in its ``Rom_Path``.

    ``check_wheel_wiring`` confirms a wheel has an emulator, but not that RL
    can find the ROM files — the layer that fails with RL's
    "Cannot find Rom … in any Rom_Paths provided".  For every Main Menu wheel
    this reads the system's ``Rom_Path`` (``|``-separated) from
    ``Settings/<System>/Emulators.ini`` ``[ROMS]`` (or flat
    ``Settings/<System>.ini`` ``[Settings]``) and the extensions RL tries the
    way RL 1.x does — ``Rom_Extension`` from the emulator's section in the
    first of the system file and ``Global Emulators.ini`` that has one (never
    from ``[ROMS]``), plus ``7z_Extensions`` when ``7z_Enabled`` — with
    ``Games.ini`` per-game overrides, and reports:

    * each ``Rom_Path`` folder that doesn't exist (moved folder, old drive
      letter);
    * games RL can't find as ``<path>\\<name>.<ext>`` or
      ``<path>\\<name>\\<name>.<ext>`` (or any matching file under
      ``<path>\\<name>\\`` with RL's ``Rom_Match_Extension=true``), with a hint
      when most of them sit in one subfolder of a ``Rom_Path`` folder, or are
      MAME alternate names (``MameRomName``) missing their empty
      ``<name>.txt`` placeholder.

    Games for which RL stops before looking (an emulator with no
    ``Rom_Extension`` or no section at all) get their own row.  PCLauncher
    wheels are included: their ``Rom_Path`` is the per-game INI folder.  A
    PCLauncher game with no extension to try isn't looked for by RL, so it
    isn't checked either.  Wheels with ``Skipchecks=Rom Only`` / ``Rom and Emu`` only get a
    folder warning, since RL doesn't look for their ROM files.  Games that a
    ``Games.ini`` ``System=`` sends to another system's settings are reported
    on their own row, judged by that system's ``Rom_Path`` and ``Skipchecks``
    as RL does.  Wheels switched off on the Main Menu are still checked, but
    capped at INFO so they can't fail ``doctor``.  Diagnosis only: the fix is
    an edit to the wheel's RL settings or ROM folder, named per row.
    """
    if not config.hyperspin_dir or not Path(config.hyperspin_dir).is_dir():
        return Check(name="ROM paths", status=Status.INFO,
                     detail="hyperspin_dir not configured; skipping")
    if not config.rocketlauncher_dir:
        return Check(name="ROM paths", status=Status.INFO,
                     detail="rocketlauncher_dir not configured; skipping")

    from .rocketlauncher import SKIP_GENERATE_CONFIG

    mm_path = Path(config.hyperspin_dir) / "Databases" / "Main Menu" / "Main Menu.xml"
    wheels = [w for w in _main_menu_wheels(mm_path) if w not in SKIP_GENERATE_CONFIG]
    if not wheels:
        return Check(name="ROM paths", status=Status.INFO, detail="no wheels on the Main Menu")

    look = _RomLookup(Path(config.rocketlauncher_dir))
    fix_types = _rom_extension_fixer(config, look, fixes_applied if fixes_applied is not None else [], write=fix)
    hidden = _hidden_main_menu_wheels(mm_path)
    parent = Check(name="ROM paths", status=Status.OK)
    for system in wheels:
        node = _wheel_rom_paths(system, look, config.databases_dir, fix_types)
        if system in hidden:
            node.name = f"{system} (hidden on the Main Menu)"
            _cap_at_info(node)
        parent.children.append(node)
    parent.status = _worst(c.status for c in parent.children)
    return parent


def _hidden_main_menu_wheels(mm_path: Path) -> set[str]:
    """Main Menu entries switched off (``enabled="False"`` / ``<enabled>No</enabled>``)."""
    from .database import _read_enabled

    try:
        with open(mm_path, "rb") as fh:
            root = ET.parse(fh).getroot()
    except (OSError, ET.ParseError):
        return set()
    return {
        (g.get("name") or "").strip() for g in root.findall("game")
        if _read_enabled(g, enabled_as_attribute=True) == "No"
    }


def _cap_at_info(check: Check) -> None:
    """Turn WARN/FAIL into INFO throughout *check*: findings on a hidden wheel
    are worth seeing, but can't break anything a player can reach."""
    if check.status in (Status.WARN, Status.FAIL):
        check.status = Status.INFO
    for child in check.children:
        _cap_at_info(child)


# ─── what HyperSpin itself shows ─────────────────────────────────────────────
#
# HyperSpin reads <hyperspin_dir>\Settings\<System>.ini and looks up media on
# its own; RocketLauncher reads neither, so every RocketLauncher check can pass
# while a wheel shows no games, or a game shows its name as text.

# Media HyperSpin looks up under a game's database name exactly as written:
# (what, folder under Media\<System>, extensions).  The video folder can be
# redirected by [video defaults] path= in the wheel's Settings INI.
_HS_GAME_MEDIA = (
    ("wheel art", ("Images", "Wheel"), (".png",)),
    ("video", ("Video",), (".mp4", ".flv", ".png")),
    ("theme", ("Themes",), (".zip",)),
)

# Names listed per wheel before "and N more".
_SPACED_NAMES_SHOWN = 5


def _hs_rom_index(folder: Path, recursive: bool) -> Optional[tuple[set[str], dict[str, set[str]]]]:
    """``(lower-cased names, {lower-cased stem: extensions})`` of the files and
    folders in *folder*, and in its subfolders when *recursive*; None when it
    can't be listed."""
    names: set[str] = set()
    try:
        if recursive:
            for _root, dirs, files in os.walk(folder):
                names.update(n.lower() for n in dirs)
                names.update(n.lower() for n in files)
        else:
            with os.scandir(folder) as it:
                names.update(entry.name.lower() for entry in it)
    except OSError:
        return None
    stems: dict[str, set[str]] = {}
    for n in names:
        stem, ext = os.path.splitext(n)
        stems.setdefault(stem, set()).add(ext[1:])
    return names, stems


def _hs_found(index: tuple[set[str], dict[str, set[str]]], names: list[str], exts: list[str]) -> bool:
    """Whether HyperSpin's ROMs-only filter finds a game under any of *names*:
    ``<name>.<ext>`` for an extension in *exts*, or any extension when it's empty."""
    listed, stems = index
    for name in names:
        low = name.lower()
        if exts:
            if any(f"{low}.{ext}" in listed for ext in exts):
                return True
        elif low in stems:
            return True
    return False


def _wheel_roms_only(
    system: str,
    ini: Path,
    exe: dict[str, str],
    config: Config,
    look: Optional[_RomLookup],
    index,
) -> Check:
    """One roms_only=true wheel's node for :func:`check_hyperspin_roms_only`."""
    node = Check(name=system, status=Status.OK)
    games, raw = _wheel_games(system, config.databases_dir)
    if not games:
        node.status = Status.INFO
        node.detail = "roms_only=true; no games in database"
        return node
    n = len(games)
    value = exe.get("rompath", "").strip().strip('"').strip()
    exts = [e.strip().lstrip(".").lower() for e in exe.get("romextension", "").split(",") if e.strip()]
    recursive = exe.get("searchsubfolders", "").strip().lower() == "true"

    def found(folder: Path) -> int:
        idx = index(folder, recursive)
        return 0 if idx is None else sum(
            1 for g in games if _hs_found(idx, [raw.get(g, g), g], exts))

    folder = _setting_folder(value, ini.parent.parent, False) if value else None
    if value and folder is None:
        node.status = Status.INFO
        node.detail = f"roms_only=true; rompath={value} can't be checked on this OS"
        return node
    steps: list[str] = []
    if folder is not None and _dir_exists(folder):
        idx = index(folder, recursive)
        if idx is None:
            node.status = Status.INFO
            node.detail = f"roms_only=true; can't list the rompath folder {value}"
            return node
        k = found(folder)
        if k:
            node.detail = f"roms_only=true: {k} of {n} games found in {value}"
            if k < n:
                node.detail += f" (HyperSpin hides the other {n - k})"
            return node
        with_ext = f"romextension={','.join(exts)}" if exts else "any extension"
        problem = f"rompath={value} holds none of its {n} games with {with_ext}"
        # The right folder with the wrong extensions?
        other: dict[str, int] = {}
        for g in games:
            for ext in set().union(*(idx[1].get(nm.lower(), set()) for nm in (raw.get(g, g), g))):
                if ext:
                    other[ext] = other.get(ext, 0) + 1
        if other:
            top = sorted(other, key=lambda e: (-other[e], e))[:3]
            steps.append(f"add {','.join(top)} to romextension= under [exe info] "
                         f"(the games there are .{', .'.join(top)} files)")
    elif value:
        problem = f"rompath={value} doesn't exist"
    else:
        problem = "rompath is empty"

    # A folder that does hold the games: RocketLauncher's Rom_Path for the
    # wheel, the same folder under roms_dir, or <roms_dir>\<System>.
    candidates: list[Path] = []
    if look is not None:
        src = look.source(system)
        if src is not None:
            candidates += [f for _el, f in src.folders if f is not None]
    if folder is not None:
        rebased = _rebased_setting(value, folder, config.roms_dir, False)
        if rebased:
            candidates.append(Path(rebased))
    if config.roms_dir:
        candidates.append(Path(config.roms_dir) / system)
    seen = {os.path.normcase(os.path.normpath(str(folder)))} if folder is not None else set()
    sep = os.sep if value.endswith(("\\", "/")) else ""
    for cand in candidates:
        key = os.path.normcase(os.path.normpath(str(cand)))
        if key in seen or not _dir_exists(cand):
            continue
        seen.add(key)
        k = found(cand)
        if k:
            new = str(cand).rstrip("\\/") + sep
            steps.insert(0, f"set rompath={new} under [exe info] (it holds {k} of the {n} games)")
            break
    if not steps:
        steps.append("point rompath under [exe info] at the folder holding this wheel's games")
    node.status = Status.WARN
    node.detail = f"roms_only=true, but {problem}, so HyperSpin lists no games"
    node.fix = (f"In {ini}, " + "; or ".join(steps)
                + "; or set roms_only=false under [filters] to list every game")
    return node


def check_hyperspin_roms_only(config: Config) -> Check:
    """Wheels whose HyperSpin "ROMs only" filter hides every game.

    With ``[filters] roms_only=true`` in ``<hyperspin_dir>\\Settings\\<System>.ini``,
    HyperSpin lists only the database games it finds as
    ``<[exe info] rompath>\\<name>.<ext>``, for an extension in the
    comma-separated ``romextension`` (counted anywhere below ``rompath`` with
    ``searchsubfolders=true``).  RocketLauncher never reads that file, so its
    ``Rom_Path`` (what ``generate-config`` writes and the ROM paths check reads)
    can be right while ``rompath`` still names an old drive after a ROM-drive
    move, and the wheel opens empty.  A relative ``rompath`` resolves from the
    HyperSpin folder, HyperSpin's working folder (``..\\Arcade\\<System>\\``).

    Per Main Menu wheel with roms_only=true: a WARN when ``rompath`` is empty,
    doesn't exist or holds none of the wheel's games, with a fix naming the
    file and key (a folder that holds the games, when one is found: the
    wheel's RocketLauncher ``Rom_Path``, the same folder under ``roms_dir`` or
    ``<roms_dir>\\<System>``).  Wheels switched off on the Main Menu are only
    INFO; wheels without roms_only=true aren't listed.  Diagnosis only.
    """
    name = "HyperSpin ROMs only"
    if not config.hyperspin_dir or not Path(config.hyperspin_dir).is_dir():
        return Check(name=name, status=Status.INFO,
                     detail="hyperspin_dir not configured; skipping")
    hs_dir = Path(config.hyperspin_dir)
    mm_path = hs_dir / "Databases" / "Main Menu" / "Main Menu.xml"
    wheels = _main_menu_wheels(mm_path)
    if not wheels:
        return Check(name=name, status=Status.INFO, detail="no wheels on the Main Menu")
    hidden = _hidden_main_menu_wheels(mm_path)
    look = _RomLookup(Path(config.rocketlauncher_dir)) if config.rocketlauncher_dir else None
    indexes: dict[tuple[str, bool], Optional[tuple[set[str], dict[str, set[str]]]]] = {}

    def index(folder: Path, recursive: bool):
        """:func:`_hs_rom_index`, once per folder per run (wheels share folders)."""
        key = (os.path.normcase(os.path.normpath(str(folder))), recursive)
        if key not in indexes:
            indexes[key] = _hs_rom_index(folder, recursive)
        return indexes[key]

    parent = Check(name=name, status=Status.OK)
    for system in wheels:
        ini = hs_dir / "Settings" / f"{system}.ini"
        data = _read_rl_ini(ini)  # the one INI reader: any case, BOM, ANSI / UTF-16
        if data.get("filters", {}).get("roms_only", "").strip().lower() != "true":
            continue
        node = _wheel_roms_only(system, ini, data.get("exe info", {}), config, look, index)
        if system in hidden:
            node.name = f"{system} (hidden on the Main Menu)"
            _cap_at_info(node)
        parent.children.append(node)

    n = len(parent.children)
    warned = sum(1 for c in parent.children if c.status == Status.WARN)
    with_filter = f"wheel{'s' if n != 1 else ''} with roms_only=true"
    if not n:
        parent.detail = "no Main Menu wheel uses roms_only=true: HyperSpin lists every database game"
    elif warned:
        parent.detail = f"{warned} of {n} {with_filter} show{'s' if warned == 1 else ''} no games in HyperSpin"
    else:
        parent.detail = f"{n} {with_filter}; see each for what it shows"
    parent.status = _worst(c.status for c in parent.children)
    return parent


# Files HyperSpin plays as a game's video, in the order it picks one: a game
# with both plays its .flv (a .png in the video folder is a still).
_HS_VIDEO_EXTS = (".flv", ".mp4")


def _hs_video_path(hs_dir: Path, system: str) -> str:
    """``[video defaults] path=`` in HyperSpin's ``Settings\\<system>.ini``,
    unquoted; "" when blank or unset (HyperSpin then reads
    ``Media\\<system>\\Video``)."""
    return _read_rl_ini(hs_dir / "Settings" / f"{system}.ini").get(
        "video defaults", {}).get("path", "").strip().strip('"').strip()


def _hs_video_names(folder: Path) -> Optional[set[str]]:
    """Lower-cased names of the video files directly in *folder* (HyperSpin
    doesn't look in subfolders); None when it doesn't exist or can't be listed."""
    try:
        with os.scandir(folder) as it:
            return {e.name.lower() for e in it
                    if e.name.lower().endswith(_HS_VIDEO_EXTS) and e.is_file()}
    except OSError:
        return None


def _wheel_video_redirect(
    system: str,
    value: str,
    hs_dir: Path,
    games: list[str],
    index,
) -> Check:
    """One wheel's node for :func:`check_video_redirects`: *value* is its
    ``path=``, *games* the names HyperSpin looks videos up under (as written
    in the database), *index* :func:`_hs_video_names`, cached."""
    from pathlib import PureWindowsPath

    ini = hs_dir / "Settings" / f"{system}.ini"
    own = hs_dir / "Media" / system / "Video"
    n = len(games)
    item = "wheel" if system == "Main Menu" else "game"  # the Main Menu's videos are its wheels'
    node = Check(name=system, status=Status.OK)

    def key(p: Path) -> str:
        return os.path.normcase(os.path.normpath(str(p)))

    def count(num: int, word: str) -> str:
        return f"{num} {word}{'s' if num != 1 else ''}"

    def with_video(folder: Optional[Path]) -> list[str]:
        """The games with a video directly in *folder*."""
        names = index(folder) if folder is not None else None
        if not names:
            return []
        return [g for g in games if any(f"{g.lower()}{ext}" in names for ext in _HS_VIDEO_EXTS)]

    def blank_fix(source: Optional[Path], copies: int) -> str:
        if source is not None and copies:
            return (f"Copy the {count(copies, 'video')} of this wheel's {item}s in {source} into {own} "
                    f"(keep the ones already there), then leave path= blank under "
                    f"[video defaults] in {ini}")
        return f"In {ini}, leave path= blank under [video defaults], so HyperSpin reads {own}"

    own_videos = with_video(own)
    k = len(own_videos)
    own_held = f"; its own {own} holds videos for {k} of its {count(n, item)}" if k else ""

    if not PureWindowsPath(value).drive and not Path(value).is_absolute():
        # .\Video\ on one cabinet's Main Menu meant Media\Main Menu\Video, and
        # .\Atari 5200\Video\ on its Atari 5200 wheel Media\Atari 5200\Video.
        node.status = Status.INFO
        node.detail = (f"path={value} is relative, and which folder HyperSpin reads it from "
                       f"isn't clear (its own folder, Media or Media\\{system}){own_held}")
        rel = PureWindowsPath(value).parts
        best: tuple[int, Optional[Path]] = (0, None)
        for base in (hs_dir / "Media", hs_dir, own.parent):
            folder = Path(os.path.normpath(base.joinpath(*rel)))
            if key(folder) != key(own):
                found = len(with_video(folder))
                if found > best[0]:
                    best = (found, folder)
        node.fix = blank_fix(best[1], best[0])
        return node

    folder = _setting_folder(value, hs_dir, False)
    if folder is None:
        node.status = Status.INFO
        node.detail = f"path={value} can't be checked on this OS"
        return node
    if key(folder) == key(own):
        node.detail = "path= names the wheel's own video folder, as a blank path= would"
        return node

    if not _dir_exists(folder):
        node.status = Status.WARN
        node.detail = (f"path={value} doesn't exist, so HyperSpin plays no video on this "
                       f"wheel, and shows no error{own_held}")
        node.fix = blank_fix(None, 0)
        # The same folder under the HyperSpin folder (R:\Arcade\Media\MAME\Video
        # after a drive move): its videos can be copied in, or path= repointed.
        moved = _rebased_setting(value, folder, str(hs_dir), False)
        if moved and key(Path(moved)) != key(own):
            found = len(with_video(Path(moved)))
            if found:
                node.fix = blank_fix(Path(moved), found) + f"; or set path={moved} there"
        return node

    there = with_video(folder)
    if not k:
        node.detail = f"videos from {value}"
        if n:
            node.detail += (f": {len(there)} of its {count(n, item)} "
                            f"{'has' if len(there) == 1 else 'have'} one there")
        return node
    node.detail = (f"path={value} sends HyperSpin elsewhere, so {count(k, 'video')} in {own} "
                   f"named after its {item}s never play{'s' if k == 1 else ''} "
                   "(HyperSpin has no per-game fallback)")
    lost = k - len(set(own_videos) & set(there))
    if lost:
        node.status = Status.WARN
        node.detail += (f"; {lost} of those {item}s {'has' if lost == 1 else 'have'} no video in "
                        f"{value}, so {'it plays' if lost == 1 else 'they play'} none")
    else:
        # Each still plays a video, just not the wheel's own copy.
        node.status = Status.INFO
        who = f"that {item} plays its" if k == 1 else f"those {item}s play their"
        node.detail += f"; {who} video from {value} instead"
    node.fix = blank_fix(folder, len(there))
    return node


def check_video_redirects(config: Config) -> Check:
    """Wheels whose ``[video defaults] path=`` hides or loses their videos.

    ``path=`` under ``[video defaults]`` in ``<hyperspin_dir>\\Settings\\<System>.ini``
    sends HyperSpin to another folder for a wheel's videos (``<name>.mp4`` /
    ``.flv``), classically the MAME wheel's ``Media\\MAME\\Video`` for MAME
    sub-wheels.  HyperSpin then reads that folder only, with no per-game
    fallback: videos in the wheel's own ``Media\\<System>\\Video`` never play,
    and a folder that doesn't exist (an old drive letter) plays none at all,
    without an error, while ``audit`` counts the videos as present.

    Per Main Menu wheel with ``path=`` set (and the Main Menu's own
    ``Settings\\Main Menu.ini``): a WARN when the folder doesn't exist, or when
    it's another folder while the wheel's own ``Video`` holds videos named
    after its games (counted) and some of those games have none in the other
    folder, so they play none (INFO when each has one there); an INFO for a
    relative ``path=``, whose base folder isn't clear.  The fix is to copy
    the videos in and leave ``path=`` blank.  A redirect with nothing in the
    wheel's own folder is OK.  Wheels switched off on the Main Menu are only
    INFO; wheels with a blank ``path=`` aren't listed.  Diagnosis only.
    """
    name = "Video redirects"
    if not config.hyperspin_dir or not Path(config.hyperspin_dir).is_dir():
        return Check(name=name, status=Status.INFO,
                     detail="hyperspin_dir not configured; skipping")
    hs_dir = Path(config.hyperspin_dir)
    mm_path = hs_dir / "Databases" / "Main Menu" / "Main Menu.xml"
    wheels = _main_menu_wheels(mm_path)
    if not wheels:
        return Check(name=name, status=Status.INFO, detail="no wheels on the Main Menu")
    hidden = _hidden_main_menu_wheels(mm_path)
    listings: dict[str, Optional[set[str]]] = {}

    def index(folder: Path) -> Optional[set[str]]:
        """:func:`_hs_video_names`, once per folder per run (wheels share folders)."""
        k = os.path.normcase(os.path.normpath(str(folder)))
        if k not in listings:
            listings[k] = _hs_video_names(folder)
        return listings[k]

    parent = Check(name=name, status=Status.OK)
    for system in ["Main Menu"] + wheels:
        value = _hs_video_path(hs_dir, system)
        if not value:
            continue
        if system == "Main Menu":
            games = [w for w in wheels if w not in hidden]
        else:
            stripped, raw = _wheel_games(system, config.databases_dir)
            games = list(dict.fromkeys(raw.get(g, g) for g in stripped))
        node = _wheel_video_redirect(system, value, hs_dir, games, index)
        if system in hidden:
            node.name = f"{system} (hidden on the Main Menu)"
            _cap_at_info(node)
        parent.children.append(node)

    n = len(parent.children)
    warned = sum(1 for c in parent.children if c.status == Status.WARN)
    with_path = f"wheel{'s' if n != 1 else ''} with [video defaults] path="
    if not n:
        parent.detail = ("no Main Menu wheel sets [video defaults] path=: each plays "
                         "its videos from Media\\<wheel>\\Video")
    elif warned:
        parent.detail = f"{warned} of {n} {with_path} lose{'s' if warned == 1 else ''} videos in HyperSpin"
    else:
        parent.detail = f"{n} {with_path}; see each for where HyperSpin reads videos"
    parent.status = _worst(c.status for c in parent.children)
    return parent


def _wheel_name_spaces(
    system: str,
    raw: dict[str, str],
    config: Config,
    look: Optional[_RomLookup],
) -> Check:
    """One wheel's node for :func:`check_game_name_spaces`."""
    from ._utils import win_safe_stem

    hs_dir = Path(config.hyperspin_dir)
    xml = find_database(system, config.databases_dir)
    spaced = sorted(raw.items(), key=lambda kv: kv[0].lower())  # (trimmed, as written)
    media = config.media_dir / system
    redirect = _hs_video_path(hs_dir, system)
    redirected = _setting_folder(redirect, hs_dir, False) if redirect else None

    def has(dirs: list[Path], stem: str, exts) -> bool:
        for d in dirs:
            for ext in exts:
                try:
                    if (d / f"{stem}{ext}").is_file():
                        return True
                except (OSError, ValueError):
                    continue
        return False

    trimmed_only: dict[str, int] = {}  # media kind -> games with it under the trimmed name only
    lost_games = 0
    as_written_media = 0
    for trimmed, as_written in spaced:
        lost = False
        for what, sub, exts in _HS_GAME_MEDIA:
            dirs = [media.joinpath(*sub)]
            if what == "video" and redirected is not None:
                dirs.append(redirected)
            if has(dirs, as_written, exts):
                as_written_media += 1
            elif has(dirs, win_safe_stem(trimmed), exts):
                trimmed_only[what] = trimmed_only.get(what, 0) + 1
                lost = True
        if lost:
            lost_games += 1

    count = len(spaced)
    shown = ", ".join(f'"{r}"' for _t, r in spaced[:_SPACED_NAMES_SHOWN])
    more = f", and {count - _SPACED_NAMES_SHOWN} more" if count > _SPACED_NAMES_SHOWN else ""
    names = "game name starts or ends" if count == 1 else "game names start or end"
    detail = (f"{count} {names} with a space: {shown}{more}; "
              "HyperSpin looks up wheel art, video and theme under the name as written")
    if lost_games:
        kinds = ", ".join(w for w, _s, _e in _HS_GAME_MEDIA if w in trimmed_only)
        detail += (f", but {lost_games} of them {'has' if lost_games == 1 else 'have'} "
                   f"{kinds} only under the trimmed name")

    example = ""
    if look is not None:
        src = look.source(system)
        for trimmed, as_written in spaced:
            rom = look.find(src, [as_written]) if src is not None else None
            if rom is not None:
                example = f' (e.g. "{rom.name}" to "{trimmed}{rom.suffix}")'
                break
    if xml is None:
        xml = config.databases_dir / system / f"{system}.xml"
    fix = (f'In {xml}, remove the spaces around each name="..." and its <description>, '
           f"then rename the ROM file to match{example}")
    if as_written_media:
        # find-orphan-media matches media to trimmed names, so it lists these.
        fix += ", and any media saved under the name as written (find-orphan-media lists it as orphaned)"
    return Check(name=system, status=Status.WARN, detail=detail, fix=fix)


def check_game_name_spaces(config: Config) -> Check:
    """Database game names with leading or trailing spaces.

    ``load_database`` strips names, but RocketLauncher and HyperSpin both get a
    ``<game name="...">`` attribute exactly as written: RocketLauncher launches
    ``Some Hack V2 .nes`` for ``name="Some Hack V2 "`` (which the ROM paths
    check finds), and HyperSpin looks for
    ``Media\\<System>\\Images\\Wheel\\Some Hack V2 .png``, its video and its
    theme.  Media is usually saved under the trimmed name, by scrapers and by
    SpinDoctor's own downloads (Windows-safe names are trimmed), and
    ``audit`` looks the trimmed name up, so everything looks present while
    HyperSpin shows the game's name as text and plays no video.

    One WARN row per visible Main Menu wheel listing the names (the first
    five, then "and N more"), noting games whose media exists only under the
    trimmed name.  Wheels switched off on the Main Menu are only INFO.
    Diagnosis only: the fix is an edit to the database XML and a ROM rename.
    """
    name = "Spaces in game names"
    if not config.hyperspin_dir or not Path(config.hyperspin_dir).is_dir():
        return Check(name=name, status=Status.INFO,
                     detail="hyperspin_dir not configured; skipping")
    mm_path = Path(config.hyperspin_dir) / "Databases" / "Main Menu" / "Main Menu.xml"
    wheels = _main_menu_wheels(mm_path)
    if not wheels:
        return Check(name=name, status=Status.INFO, detail="no wheels on the Main Menu")
    hidden = _hidden_main_menu_wheels(mm_path)
    look = _RomLookup(Path(config.rocketlauncher_dir)) if config.rocketlauncher_dir else None

    parent = Check(name=name, status=Status.OK)
    total = 0
    for system in wheels:
        raw = _raw_game_names(system, config.databases_dir)
        if not raw:
            continue
        total += len(raw)
        node = _wheel_name_spaces(system, raw, config, look)
        if system in hidden:
            node.name = f"{system} (hidden on the Main Menu)"
            _cap_at_info(node)
        parent.children.append(node)

    if not parent.children:
        parent.detail = (f"no game name starts or ends with a space on the Main Menu's "
                         f"{len(wheels)} wheel{'s' if len(wheels) != 1 else ''}")
    else:
        n = len(parent.children)
        parent.detail = (f"{total} game name{'s' if total != 1 else ''} on {n} wheel"
                         f"{'s' if n != 1 else ''} start or end with a space")
    parent.status = _worst(c.status for c in parent.children)
    return parent


# Game names read as 0 listed per wheel before "and N more".
_ZERO_NAMES_SHOWN = 5


def check_zero_game_names(config: Config) -> Check:
    """Game names AutoHotkey reads as the number 0, which RocketLauncher can't start.

    RocketLauncher (AutoHotkey 1.1) stops with "No romName/dbName was supplied
    to RocketLauncher.exe" when its game name is false, and AutoHotkey takes a
    name that is a number equal to 0 as false: ``0``, ``00``, ``0x0``,
    ``0.0``, ``.0``, ``-0``, with or without spaces around it
    (:func:`spindoctor._ahk.ahk_reads_as_zero`).  HyperSpin passes the
    ``<game name="...">`` attribute as written, so that is what is checked.

    One FAIL row per visible Main Menu wheel naming the games (the first five,
    then "and N more") with a name to give the first; wheels switched off on
    the Main Menu are only INFO.  Diagnosis only: the fix renames the game.
    """
    from ._ahk import ahk_reads_as_zero, zero_name_suggestion

    name = "Game names read as 0"
    if not config.hyperspin_dir or not Path(config.hyperspin_dir).is_dir():
        return Check(name=name, status=Status.INFO,
                     detail="hyperspin_dir not configured; skipping")
    mm_path = Path(config.hyperspin_dir) / "Databases" / "Main Menu" / "Main Menu.xml"
    wheels = _main_menu_wheels(mm_path)
    if not wheels:
        return Check(name=name, status=Status.INFO, detail="no wheels on the Main Menu")
    hidden = _hidden_main_menu_wheels(mm_path)

    parent = Check(name=name, status=Status.OK)
    total = 0
    for system in wheels:
        games, raw = _wheel_games(system, config.databases_dir)
        zero = sorted({raw.get(g, g) for g in games if ahk_reads_as_zero(raw.get(g, g))},
                      key=str.casefold)
        if not zero:
            continue
        total += len(zero)
        count = len(zero)
        shown = ", ".join(f'"{n}"' for n in zero[:_ZERO_NAMES_SHOWN])
        more = f", and {count - _ZERO_NAMES_SHOWN} more" if count > _ZERO_NAMES_SHOWN else ""
        xml = (find_database(system, config.databases_dir)
               or config.databases_dir / system / f"{system}.xml")
        node = Check(
            name=system, status=Status.FAIL,
            detail=(f"{count} game name{'s' if count != 1 else ''} AutoHotkey reads as the "
                    f"number 0: {shown}{more}; RocketLauncher stops with \"No romName/dbName "
                    f"was supplied\" and {'the game doesn' if count == 1 else 'they don'}'t start"),
            fix=(f'In {xml}, give {"it" if count == 1 else "each"} another name (e.g. '
                 f'name="{zero[0]}" to name="{zero_name_suggestion(zero[0], system)}") and keep '
                 "its <description>, which the wheel shows; rename what is named after the game "
                 "to match: its ROM file (a PC game's PCLauncher INI and [section]), wheel art, "
                 "video and theme"),
        )
        if system in hidden:
            node.name = f"{system} (hidden on the Main Menu)"
            _cap_at_info(node)
        parent.children.append(node)

    if not parent.children:
        parent.detail = (f"no game name on the Main Menu's {len(wheels)} wheel"
                         f"{'s' if len(wheels) != 1 else ''} is read as 0")
    else:
        n = len(parent.children)
        parent.detail = (f"{total} game name{'s' if total != 1 else ''} on {n} wheel"
                         f"{'s' if n != 1 else ''} can't be started: AutoHotkey reads "
                         f"{'it' if total == 1 else 'them'} as 0")
    parent.status = _worst(c.status for c in parent.children)
    return parent


# Wheel art HyperSpin accepts, looked up under the database name as written.
_HS_WHEEL_ART_EXTS = (".png", ".swf")
# Characters Windows refuses in a file name: no art can be named after them.
_NOT_IN_FILE_NAMES = frozenset('\\/:*?"<>|')
# SpinDoctor's ranked wheels (the recent.py / playtime.py defaults) list games
# by date or by plays, not A-Z, so jumping a letter means nothing there.
_RANKED_WHEELS = frozenset({"recently played", "most played"})
# Game names, and first characters, listed per wheel before "and N more".
_ART_NAMES_SHOWN = 5
_LETTERS_SHOWN = 12


def _file_stems(folder: Path, exts: tuple[str, ...]) -> Optional[set[str]]:
    """Lower-cased stems of the files in *folder* ending in one of *exts*
    (lower case, dot included; ``..png`` is the stem ``.``); None when the
    folder is missing or can't be listed."""
    stems: set[str] = set()
    try:
        with os.scandir(folder) as it:
            for entry in it:
                low = entry.name.lower()
                ext = next((e for e in exts if low.endswith(e)), None)
                if ext and len(low) > len(ext) and entry.is_file():
                    stems.add(low[:-len(ext)])
    except OSError:
        return None
    return stems


@dataclass
class _HsWheelView:
    """What one visible wheel lists, for :func:`check_wheel_art` and
    :func:`check_letter_art`."""
    system: str
    ini: Path
    wheels_only: bool
    parents_only: bool
    # (name as written, description) of each game HyperSpin can list before
    # the wheels_only filter: enabled, and parents only with parents_only=true.
    listed: list[tuple[str, str]]
    no_art: set[str]  # names as written, from *listed*, with no wheel art

    def shown(self) -> list[tuple[str, str]]:
        """The games HyperSpin puts on the wheel."""
        if not self.wheels_only:
            return self.listed
        return [g for g in self.listed if g[0] not in self.no_art]


def _hs_listed_games(system: str, databases_dir: Path, parents_only: bool) -> list[tuple[str, str]]:
    """``(name as written, description)`` per database game HyperSpin lists
    before its art filters: not ``<enabled>No</enabled>``, and with
    *parents_only* not a clone (a ``<cloneof>`` naming another game)."""
    try:
        games = read_games(system, databases_dir).games
    except Exception:  # noqa: BLE001 — DB integrity is check_databases' job
        return []
    raw = _wheel_games(system, databases_dir)[1] if games else {}
    listed: list[tuple[str, str]] = []
    for name, game in games.items():
        if game.enabled == "No":
            continue
        clone = (game.cloneof or "").strip()
        if parents_only and clone and clone.lower() != name.lower():
            continue
        listed.append((raw.get(name, name), (game.description or "").strip() or name))
    return listed


def _hs_wheel_views(config: Config) -> Optional[list[_HsWheelView]]:
    """One view per Main Menu wheel switched on, the Main Menu itself first;
    None when there's no HyperSpin folder or Main Menu."""
    if not config.hyperspin_dir or not Path(config.hyperspin_dir).is_dir():
        return None
    hs_dir = Path(config.hyperspin_dir)
    mm_path = hs_dir / "Databases" / "Main Menu" / "Main Menu.xml"
    wheels = _main_menu_wheels(mm_path)
    if not wheels:
        return None
    hidden = _hidden_main_menu_wheels(mm_path)
    on = [w for w in wheels if w not in hidden]
    views: list[_HsWheelView] = []
    for system in ["Main Menu"] + on:
        ini = hs_dir / "Settings" / f"{system}.ini"
        filters = _read_rl_ini(ini).get("filters", {})
        wheels_only = filters.get("wheels_only", "").strip().lower() == "true"
        parents_only = filters.get("parents_only", "").strip().lower() == "true"
        if system == "Main Menu":
            listed = [(w, w) for w in on]
        else:
            listed = _hs_listed_games(system, config.databases_dir, parents_only)
        art = _file_stems(config.media_dir / system / "Images" / "Wheel", _HS_WHEEL_ART_EXTS) or set()
        no_art = {name for name, _d in listed
                  if name.lower() not in art or not _NOT_IN_FILE_NAMES.isdisjoint(name)}
        views.append(_HsWheelView(system, ini, wheels_only, parents_only, listed, no_art))
    return views


def _wheel_art_node(view: _HsWheelView, config: Config) -> Check:
    """One wheel's node for :func:`check_wheel_art`."""
    missing = [name for name, _d in view.listed if name in view.no_art]
    k, n = len(missing), len(view.listed)
    of = f"{n:,} {'parent ' if view.parents_only else ''}game{'s' if n != 1 else ''}"
    names = _some([f'"{m}"' for m in missing], _ART_NAMES_SHOWN)
    folder = config.media_dir / view.system / "Images" / "Wheel"
    add = f"Add wheel art to {folder} as <name>.png"
    if view.system != "Main Menu":
        add += f' (spindoctor fetch-media --system "{view.system}" --types wheel --apply)'
    node = Check(name=view.system, status=Status.INFO)
    if not view.wheels_only:
        node.detail = (f"{k:,} of {of} {'has' if k == 1 else 'have'} no wheel art, "
                       f"so HyperSpin shows {'its' if k == 1 else 'their'} name as plain text: {names}")
        node.fix = add
        return node
    if k == n:
        node.status = Status.WARN
        node.detail = (f"wheels_only=true, but none of its {of} has wheel art, "
                       "so HyperSpin lists no games")
    else:
        node.detail = (f"wheels_only=true hides {k:,} of {of} from the wheel, "
                       f"as {'it has' if k == 1 else 'they have'} no wheel art: {names}")
    node.fix = f"{add}, or set wheels_only=false under [filters] in {view.ini} to list them as text"
    return node


def check_wheel_art(config: Config) -> Check:
    """Games with no wheel art: shown as plain text, or hidden by wheels_only.

    HyperSpin shows each game by its wheel art,
    ``Media\\<System>\\Images\\Wheel\\<name>.png`` (or ``.swf``) under the
    database name as written.  A game without it shows its name as plain
    text, unless the wheel's ``Settings\\<System>.ini`` has ``[filters]
    wheels_only=true``: then HyperSpin leaves the game off the wheel, so a game
    added to the database can't be seen or picked until it gets art, while
    every ROM check passes.  Games ``parents_only=true`` hides anyway (clones)
    aren't counted, nor are ``<enabled>No</enabled>`` games.  The Main Menu is
    checked too: its games are the systems, with art under
    ``Media\\Main Menu\\Images\\Wheel``.

    One INFO row per wheel with games lacking art, saying how they show and
    naming the first five; a WARN when wheels_only=true hides every game, as
    the wheel then opens empty.  Wheels switched off on the Main Menu are
    skipped.  Diagnosis only.
    """
    name = "Wheel art"
    views = _hs_wheel_views(config)
    if views is None:
        return Check(name=name, status=Status.INFO,
                     detail="hyperspin_dir or its Main Menu not found; skipping")
    parent = Check(name=name, status=Status.OK)
    hidden = [0, 0]  # games, wheels
    text = [0, 0]
    for view in views:
        if not view.no_art:
            continue
        parent.children.append(_wheel_art_node(view, config))
        tally = hidden if view.wheels_only else text
        tally[0] += len(view.no_art)
        tally[1] += 1

    def count(games: int, wheels: int) -> str:
        return f"{games:,} game{'s' if games != 1 else ''} on {wheels} wheel{'s' if wheels != 1 else ''}"

    parts = []
    if hidden[1]:
        parts.append(f"wheels_only=true hides {count(*hidden)} (no wheel art)")
    if text[1]:
        parts.append(f"{count(*text)} show as plain text (no wheel art)")
    wheels = len(views) - 1
    parent.detail = "; ".join(parts) or (
        f"every game on the Main Menu and its {wheels} wheel{'s' if wheels != 1 else ''} has wheel art")
    parent.status = _worst(c.status for c in parent.children)
    return parent


def check_letter_art(config: Config) -> Check:
    """First characters with no letter art for HyperSpin's letter jump.

    Jumping to the next letter (HyperSpin's skip keys) shows
    ``Media\\<System>\\Images\\Letters\\<char>.png`` for the first character
    of the game's description.  A wheel with no ``Letters`` folder, or one
    with no ``.png`` in it, has no letter to show for any game; a missing
    picture for one character (``$``, ``.``, a digit) shows nothing for those
    games only.  Only games on the wheel count: clones are left out with
    ``parents_only=true``, and games without wheel art with
    ``wheels_only=true``.  Characters no file can be named after (``"``,
    ``?``, ...) are skipped.

    Per visible Main Menu wheel: a WARN when the folder is missing or empty,
    an INFO listing the characters with no picture otherwise.  The Main Menu
    (systems in your own order) and SpinDoctor's ranked Recently Played and
    Most Played wheels (by date and by plays, not A-Z) are skipped, as are
    wheels switched off on the Main Menu.  Diagnosis only.
    """
    name = "Letter art"
    views = _hs_wheel_views(config)
    if views is None:
        return Check(name=name, status=Status.INFO,
                     detail="hyperspin_dir or its Main Menu not found; skipping")
    parent = Check(name=name, status=Status.OK)
    checked = 0
    for view in views:
        if view.system == "Main Menu" or view.system.lower() in _RANKED_WHEELS:
            continue
        initials = sorted({d[:1].lower() for _n, d in view.shown()
                           if d and d[:1].isprintable() and not d[:1].isspace()
                           and d[:1] not in _NOT_IN_FILE_NAMES})
        if not initials:
            continue
        checked += 1
        folder = config.media_dir / view.system / "Images" / "Letters"
        letters = _file_stems(folder, (".png",))
        n = len(initials)
        chars = f"{n} first character{'s' if n != 1 else ''}"
        if not letters:
            why = "no Letters folder" if letters is None else "no .png letters in its Letters folder"
            listed = _some(['"' + c + '"' for c in initials], _LETTERS_SHOWN)
            parent.children.append(Check(
                name=view.system, status=Status.WARN,
                detail=(f"{why}, so HyperSpin has no letter to show when you jump to the "
                        f"next letter ({chars}: {listed})"),
                fix=(f"Copy a letter set (a.png to z.png, 0.png to 9.png) into {folder}; "
                     "another wheel's Images\\Letters set works"),
            ))
            continue
        missing = [c for c in initials if c not in letters]
        if missing:
            listed = _some(['"' + c + '"' for c in missing], _LETTERS_SHOWN)
            files = _some(['"' + c + '.png"' for c in missing], _LETTERS_SHOWN)
            parent.children.append(Check(
                name=view.system, status=Status.INFO,
                detail=f"no letter art for {len(missing)} of {chars}: {listed}",
                fix=f"Add {files} to {folder}",
            ))

    empty = sum(1 for c in parent.children if c.status == Status.WARN)
    some = len(parent.children) - empty
    parts = []
    if empty:
        parts.append(f"{empty} wheel{'s have' if empty != 1 else ' has'} no letter art at all")
    if some:
        parts.append(f"{some} wheel{'s miss' if some != 1 else ' misses'} letters for some first characters")
    parent.detail = "; ".join(parts) or (
        f"every first character on {checked} wheel{'s' if checked != 1 else ''} has letter art")
    parent.status = _worst(c.status for c in parent.children)
    return parent


# HyperSpin 1.5 lays a theme out on this canvas and stretches it to the screen.
_THEME_CANVAS = (1024, 768)
# How far out of shape a video may play, in whole percent (1.10x too wide is
# 10%): from 10% it plainly looks stretched and warns, 5-9% is only listed.
# 4:3 videos in a full-screen box on a 16:9 screen are 33% too wide.
_THEME_WARN_OFF = 10
_THEME_SLIGHT_OFF = 5
# forceaspect values HyperSpin 1.5 was seen to fill the <video> box with, w by
# h whatever the clip's own shape.  With no forceaspect it keeps each clip's
# own shape on the canvas, which the screen then stretches.  Other values
# (vertical, false, ...) weren't seen, so those boxes aren't judged.
_THEME_FILL_ASPECTS = ("both", "none", "horizontal")
# What HyperSpin plays from a Video folder, in the order it picks one: a game
# with both videos plays its .flv, and one with no video shows its .png still
# in the same box.
_THEME_CLIP_EXTS = (".flv", ".mp4", ".png")
# A picture at a TV's or monitor's own low-resolution pixel grid, as emulator
# snaps and screenshots store it (a 304x224 arcade snap, a 320x200 computer
# screen), was drawn for a 4:3 screen (3:4 for a vertical game), so that is
# its real shape.  A frame is one when its shorter side is one of these lines
# (its width, for an arcade monitor on its side), or it is one of these
# doubled, interlaced or TV-standard frames (long side, short side), and it
# is neither wider than _GRID_WIDEST (426x240 is 16:9) nor nearly square.
_GRID_LINES = frozenset({192, 200, 224, 232, 239, 240, 256, 272, 288})
_GRID_FRAMES = frozenset({
    (512, 446), (510, 448), (512, 448), (512, 478), (512, 480), (682, 642), (684, 642), (768, 672),
    (576, 448), (640, 448), (640, 350), (720, 350), (640, 400), (720, 400), (640, 512), (768, 512),
    (704, 480), (720, 480), (720, 486), (704, 576), (720, 576)})
_GRID_WIDEST = 1.75
_GRID_SQUAREST = 1.05
# Wheels with a screen of their own (handhelds, LCD games, two-screen and
# vector consoles), matched as words in the wheel's name: their clips are
# that screen's shape, so no pixel grid is assumed (a Game Boy at 2x is
# 320x288, a Game Boy Advance at 3x 720x480, a DS's two screens 256x384).
_OWN_SCREEN_WORDS = (
    r"\b(game ?boy|gba|gbc|nintendo ds|nds|dsi|[23]ds|virtual ?boy|game ?gear|lynx|wonderswan|"
    r"neo ?geo pocket|ngp|psp|vita|pok[eé]mon mini|supervision|mega ?duck|n-gage|game ?& ?watch|"
    r"game and watch|game\.com|game master|game pocket|handheld|lcd|adventure vision|microvision|vectrex)\b")
# Videos read per wheel, spread through the folder, to learn their usual shape.
_THEME_VIDEO_SAMPLE = 25
# Games named per wheel whose own theme stretches their video.
_THEME_GAMES_SHOWN = 5
_NAMED_SHAPES = ((16 / 9, "16:9"), (4 / 3, "4:3"), (3 / 2, "3:2"), (5 / 4, "5:4"), (10 / 9, "10:9"),
                 (1.0, "1:1"), (5 / 6, "5:6"), (3 / 4, "3:4"), (2 / 3, "2:3"), (9 / 16, "9:16"))


def _shape_text(ratio: float) -> str:
    """*ratio* (width / height) as ``4:3`` when within 1% of a common shape,
    else as ``1.85:1``."""
    for value, text in _NAMED_SHAPES:
        if abs(ratio / value - 1) <= 0.01:
            return text
    return f"{ratio:.2f}:1"


def _theme_zips(folder: Path) -> "dict[str, Path]":
    """The zips in a wheel's ``Themes`` folder as ``{name.lower(): path}``:
    ``default`` is the wheel's main theme, the others games' own
    (``<game>.zip``); {} when there are none."""
    zips: "dict[str, Path]" = {}
    try:
        with os.scandir(folder) as it:
            for entry in it:
                stem, ext = os.path.splitext(entry.name)
                if ext.lower() == ".zip" and entry.is_file():
                    zips[stem.lower()] = folder / entry.name
    except OSError:
        pass
    return zips


def _default_theme_zip(folder: Path) -> Optional[Path]:
    """``Default.zip`` in a wheel's ``Themes`` folder, any case; None if absent."""
    return _theme_zips(folder).get("default")


def _theme_xml(zip_path: Path, unreadable: "Optional[dict[Path, str]]" = None) -> Optional[str]:
    """A theme zip's ``Theme.xml`` with its ``<!-- -->`` comments taken out;
    None when there's no readable one.  HyperSpin reads the one at the zip's
    root; one in a folder is read only when the root has none.  A zip that
    can't be read is added to *unreadable*, with what went wrong."""
    import re
    import zipfile

    try:
        with zipfile.ZipFile(zip_path) as zf:
            found = [n for n in zf.namelist() if n.replace("\\", "/").rsplit("/", 1)[-1].lower() == "theme.xml"]
            entry = next((n for n in found if "/" not in n.replace("\\", "/")), found[0] if found else None)
            if entry is None:
                return None
            text = zf.read(entry).decode("utf-8", errors="replace")
    except Exception as e:  # noqa: BLE001 - a damaged zip raises zlib.error, EOFError, struct.error, ...
        if unreadable is not None:
            unreadable[zip_path] = str(e) or type(e).__name__
        return None
    return re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)


def _video_element(text: Optional[str]) -> Optional[dict]:
    """The ``<video>`` element's attributes (names lower-cased) in a
    ``Theme.xml`` *text*; None when it has none.  Read with a pattern, not an
    XML parser: hand-made themes aren't always valid XML."""
    import re

    m = re.search(r"<video\b([^>]*)>", text or "", re.IGNORECASE)
    if not m:
        return None
    return {k.lower(): v for k, v in re.findall(r'([\w-]+)\s*=\s*"([^"]*)"', m.group(1))}


def _theme_video_box(zip_path: Path) -> Optional[dict]:
    """The ``<video>`` element's attributes (names lower-cased) in a theme
    zip's ``Theme.xml`` (:func:`_theme_xml`); None when there's no readable
    one or it has no ``<video>``."""
    return _video_element(_theme_xml(zip_path))


def _theme_has_no_video(zip_path: Path, unreadable: "Optional[dict[Path, str]]" = None) -> bool:
    """True when a theme zip's ``Theme.xml`` is read and has no ``<video>``
    element: HyperSpin then shows no video or still with that theme.
    *unreadable* as in :func:`_theme_xml`."""
    text = _theme_xml(zip_path, unreadable)
    return text is not None and _video_element(text) is None


def _hs_video_folder(config: Config, system: str) -> Path:
    """The folder HyperSpin plays *system*'s game videos from: its
    ``[video defaults] path=`` when that's a folder (absolute, or under
    ``Media`` or the HyperSpin folder), else ``Media\\<system>\\Video``."""
    from pathlib import PureWindowsPath

    hs_dir = Path(config.hyperspin_dir)
    raw = _hs_video_path(hs_dir, system)
    if raw:
        win = PureWindowsPath(raw)
        # A cabinet writes Windows paths; Path(raw) also covers a native
        # absolute path, which PureWindowsPath doesn't count as absolute off Windows.
        if win.drive or win.is_absolute() or Path(raw).is_absolute():
            candidates = [Path(raw)]
        else:
            rel = Path(*[p for p in win.parts if p != "."]) if win.parts else Path()
            candidates = [config.media_dir / rel, hs_dir / rel]
        for folder in candidates:
            if folder.is_dir():
                return folder
    return config.media_dir / system / "Video"


def _hs_game_videos(folder: Path) -> "dict[str, str]":
    """``{game name.lower(): file name}`` of what HyperSpin plays for each
    game from *folder*: its video (an ``.flv`` before an ``.mp4``), else its
    ``.png`` still; {} if the folder can't be listed."""
    found: "dict[str, str]" = {}
    try:
        with os.scandir(folder) as it:
            for entry in it:
                stem, ext = os.path.splitext(entry.name)
                ext, key = ext.lower(), stem.lower()
                if ext not in _THEME_CLIP_EXTS or not entry.is_file():
                    continue
                have = found.get(key)
                if have is None or _THEME_CLIP_EXTS.index(ext) < _THEME_CLIP_EXTS.index(
                        os.path.splitext(have)[1].lower()):
                    found[key] = entry.name
    except OSError:
        pass
    return found


def _clip_shape(path: Path, system: str = "") -> "Optional[tuple[float, float]]":
    """``(shape, real shape)``, each width / height, of a game's video or
    ``.png`` still on *system*'s wheel: the shape the file is shown at (its
    pixel shape applied), and the one it's meant to have, 4:3 (3:4 upright)
    for a picture at a TV's or monitor's own pixel grid (:data:`_GRID_LINES`,
    :data:`_GRID_FRAMES`) unless the wheel has a screen of its own
    (:data:`_OWN_SCREEN_WORDS`; a Main Menu clip is its wheel's); None when
    its size can't be read."""
    import re

    if path.suffix.lower() == ".png":
        from .fileinfo import _png_dimensions

        try:
            size: "Optional[tuple[int, int]]" = _png_dimensions(path)
        except (OSError, ValueError):
            return None
    else:
        from .introvideo import video_frame_size

        size = video_frame_size(path)
    if not size or size[0] <= 0 or size[1] <= 0:
        return None
    w, h = size
    shape = w / h
    if system == "Main Menu":
        system = path.stem
    if re.search(_OWN_SCREEN_WORDS, system, re.IGNORECASE):
        return shape, shape
    grid = min(w, h) in _GRID_LINES or (max(w, h), min(w, h)) in _GRID_FRAMES
    if grid and _GRID_SQUAREST < max(shape, 1 / shape) < _GRID_WIDEST:
        return shape, (4 / 3 if shape > 1 else 3 / 4)
    return shape, shape


def _video_shapes(folder: Path, files: "list[str]", system: str = "") -> "list[tuple[float, float, str]]":
    """``(real shape, shape, game name)`` (see :func:`_clip_shape`) of up to
    :data:`_THEME_VIDEO_SAMPLE` of the video or still *files* in *folder*,
    spread through them A-Z, sorted by real shape; [] if none can be read."""
    names = sorted(files, key=str.lower)
    step = max(1, len(names) // _THEME_VIDEO_SAMPLE)
    shapes = []
    for file_name in names[::step][:_THEME_VIDEO_SAMPLE]:
        clip = _clip_shape(folder / file_name, system)
        if clip:
            shapes.append((clip[1], clip[0], os.path.splitext(file_name)[0]))
    return sorted(shapes)


def _theme_box_size(box: Optional[dict]) -> "Optional[tuple[float, float, bool]]":
    """A ``<video>`` box's ``w``, ``h`` and whether HyperSpin fills it: True
    with a ``forceaspect`` in :data:`_THEME_FILL_ASPECTS`, False with none
    (each clip keeps its own shape on the canvas).  None with another
    ``forceaspect`` or no usable size (nothing to judge)."""
    if not box:
        return None
    aspect = box.get("forceaspect", "").strip().lower()
    if aspect and aspect not in _THEME_FILL_ASPECTS:
        return None
    try:
        w, h = float(box.get("w", "")), float(box.get("h", ""))
    except ValueError:
        return None
    return (w, h, bool(aspect)) if w > 0 and h > 0 else None


def _theme_scale(screen: "tuple[int, int]") -> "tuple[float, float]":
    """Screen pixels per canvas unit, across and down."""
    return screen[0] / _THEME_CANVAS[0], screen[1] / _THEME_CANVAS[1]


def _theme_shown(size: "tuple[float, float, bool]", shape: float, screen: "tuple[int, int]") -> float:
    """The shape on *screen* of a clip of *shape* (as the file is shown) in a
    box of *size* (:func:`_theme_box_size`): the box's, when HyperSpin fills
    it; else the clip's own, stretched with the canvas."""
    sx, sy = _theme_scale(screen)
    return (size[0] * sx) / (size[1] * sy) if size[2] else shape * sx / sy


def _theme_off(stretch: float) -> int:
    """How far out of shape, in whole percent (cut, not rounded: 9.7% is
    9), a video shown *stretch* times too wide (below 1: too tall) is."""
    return int((max(stretch, 1 / stretch) - 1) * 100 + 1e-9)


def _theme_fits(stretch: float) -> bool:
    """True when a video shown *stretch* times too wide (below 1: too tall)
    still looks its own shape (under :data:`_THEME_WARN_OFF`)."""
    return _theme_off(stretch) < _THEME_WARN_OFF


def _theme_stretch_text(stretch: float) -> str:
    """*stretch* as ``1.33x too wide`` or ``1.77x too tall``, cut to two
    decimals as :func:`_theme_off` is (1.097x is ``1.09x``, under 10%)."""
    times = max(stretch, 1 / stretch)
    return f"{int(times * 100 + 1e-9) / 100:.2f}x too {'wide' if stretch > 1 else 'tall'}"


def _theme_units(value: float) -> str:
    """A canvas size as a theme writes it: ``341.3``, ``768``."""
    text = f"{value:.1f}"
    return text[:-2] if text.endswith(".0") else text


def _theme_fitted_box(size: "tuple[float, float, bool]", shape: float, screen: "tuple[int, int]") -> str:
    """``w="..." h="..."``: the largest box inside *size*'s that is *shape*
    on *screen*.  A box's ``x`` and ``y`` are its center, so it stays put."""
    sx, sy = _theme_scale(screen)
    ratio = shape * sy / sx                     # width / height in canvas units
    w, h = size[0], size[1]
    if w / h > ratio:
        w = h * ratio
    else:
        h = w / ratio
    return f'w="{_theme_units(w)}" h="{_theme_units(h)}"'


def _main_theme_shape(config: Config, system: str, screen: "tuple[int, int]",
                      files: "Optional[list[str]]" = None) -> "Optional[tuple[Check, str]]":
    """A wheel's main theme (or the Main Menu's) for
    :func:`check_theme_video_shape` on a *screen* (width, height), and why:
    OK (``ok``); INFO when its videos play 5-9% out of shape (``slight``),
    or it fits the usual shape but some videos are another (``odd``); WARN
    when it stretches the videos 10% or more (``warn``).  None when there's
    nothing to compare (no ``Default.zip``, a ``forceaspect`` that isn't
    judged, no usable box, or no readable video).

    *files* are the videos (or stills) of the games that use the main theme
    (file names in the wheel's video folder); without, all the wheel's."""
    themes = config.media_dir / system / "Themes"
    theme = _default_theme_zip(themes)
    box = _theme_video_box(theme) if theme else None
    size = _theme_box_size(box)
    if size is None or theme is None or box is None:
        return None
    folder = _hs_video_folder(config, system)
    if files is None:
        files = list(_hs_game_videos(folder).values())
    shapes = _video_shapes(folder, files, system)
    if not shapes:
        return None
    clip, file_shape, _game = shapes[len(shapes) // 2]
    read = len(shapes)
    sx, sy = _theme_scale(screen)
    shown = _theme_shown(size, file_shape, screen)
    stretch = shown / clip
    item = "wheel" if system == "Main Menu" else "game"
    usual = f"its videos are {_shape_text(clip)} (the usual shape of {read} read)"
    if size[2]:
        said = f"the theme's video box is {_shape_text(shown)} on the {screen[0]}x{screen[1]} screen, {usual}"
    else:
        said = (f"the theme's <video> has no forceaspect, so each video keeps its own shape on the "
                f"{_THEME_CANVAS[0]}x{_THEME_CANVAS[1]} canvas, which the {screen[0]}x{screen[1]} screen "
                f"draws {sx / sy:.2f}x as wide; {usual}")
    box_shape = f"w x {sx:.4g} : h x {sy:.4g} = video width : height"
    both = "" if size[2] else ', and forceaspect="both"'
    own_copy = (f"give those {item}s their own copy of the theme, {themes}\\<{item}>.zip, "
                f"with a box of their shape ({box_shape}){both}")
    now = f'now w="{box.get("w")}" h="{box.get("h")}"' + ("" if size[2] else " and no forceaspect")
    fix = (f"In Theme.xml in {theme}, give <video> the videos' shape on screen, {box_shape} ({now})"
           f"{both}: for {_shape_text(clip)} videos {_theme_fitted_box(size, clip, screen)} "
           "is the largest such box inside it. Or use a theme made for this system")

    def odd_ones(odd: "list[tuple[float, float, str]]") -> str:
        return (f"{len(odd)} of the {read} read {'is' if len(odd) == 1 else 'are'} "
                f"{_shape_text(odd[len(odd) // 2][0])}: "
                + _some(sorted((f'"{g}"' for _r, _s, g in odd), key=str.lower), _THEME_GAMES_SHOWN))

    off = _theme_off(stretch)
    if off < _THEME_WARN_OFF:
        # One box can't fit clips of two shapes: the odd ones need their own.
        odd = [s for s in shapes if not _theme_fits(_theme_shown(size, s[1], screen) / s[0])]
        if off >= _THEME_SLIGHT_OFF:
            if odd:
                fix += f". Some videos are another shape ({odd_ones(odd)}): {own_copy}"
            return Check(
                name=system, status=Status.INFO,
                detail=(f"its videos play {_theme_stretch_text(stretch)}, {off}% out of shape "
                        f"(under {_THEME_WARN_OFF}%): {said}"),
                fix=fix,
            ), "slight"
        if not odd:
            return Check(name=system, status=Status.OK, detail=said), "ok"
        return Check(
            name=system, status=Status.INFO,
            detail=f"some videos are another shape and play stretched ({odd_ones(odd)}); {said}",
            fix=f"One box can't fit videos of two shapes: {own_copy}",
        ), "odd"
    odd = [s for s in shapes if not _theme_fits(clip / s[0])]
    if odd:
        fix += (f". Not all its videos are that shape ({odd_ones(odd)}), "
                f"and one box can't fit them all: {own_copy}")
    return Check(
        name=system, status=Status.WARN,
        detail=f"its videos play {_theme_stretch_text(stretch)}: {said}",
        fix=fix,
    ), "warn"


def _game_themes_node(system: str, screen: "tuple[int, int]", themes: Path, folder: Path,
                      own: "list[tuple[str, Path, str]]",
                      unreadable: "dict[Path, str]") -> "tuple[Optional[Check], int, int, int, list[str]]":
    """Games' own themes on one wheel (wheels' own themes on the Main Menu)
    for :func:`check_theme_video_shape`: *own* lists each game's name, the
    theme zip it uses and its video's (or still's) file name in *folder*.
    The node naming the games whose theme stretches their video, a WARN
    (None when none does, an INFO when all are only 5-9% out of shape); how
    many were checked; how many stretch 10% or more; how many 5-9%; and the
    games whose theme has no ``<video>`` at all (quoted names).  *unreadable*
    as in :func:`_theme_xml`."""
    sx, sy = _theme_scale(screen)
    sizes: "dict[Path, tuple[Optional[tuple[float, float, bool]], bool]]" = {}
    checked, bad, slight, blind = 0, [], [], []
    for name, theme, video in own:
        if theme not in sizes:
            text = _theme_xml(theme, unreadable)
            box = _video_element(text)
            sizes[theme] = _theme_box_size(box), text is not None and box is None
        size, no_box = sizes[theme]
        if no_box:
            blind.append(f'"{name}"')
            continue
        clip = _clip_shape(folder / video, system) if size else None
        if not size or not clip:
            continue
        checked += 1
        stretch = _theme_shown(size, clip[0], screen) / clip[1]
        off = _theme_off(stretch)
        if off >= _THEME_WARN_OFF:
            bad.append(f'"{name}" ({_theme_stretch_text(stretch)})')
        elif off >= _THEME_SLIGHT_OFF:
            slight.append(f'"{name}" ({_theme_stretch_text(stretch)})')
    if not bad and not slight:
        return None, checked, 0, 0, blind
    item = "wheel" if system == "Main Menu" else "game"
    whose = f"{item}'s own theme" if checked == 1 else f"{item}s' own themes"
    a_little = f"a little out of shape ({_THEME_SLIGHT_OFF}-{_THEME_WARN_OFF - 1}%)"
    parts = []
    if bad:
        n = len(bad)
        parts.append(f"{n} of {checked} {whose} stretch{'es' if n == 1 else ''} {'its' if n == 1 else 'their'} "
                     f"video: {_some(bad, _THEME_GAMES_SHOWN)}")
    if slight:
        n = len(slight)
        lead = f"{n} more" if bad else f"{n} of {checked} {whose}"
        parts.append(f"{lead} play{'s' if n == 1 else ''} {'its' if n == 1 else 'their'} video {a_little}: "
                     f"{_some(slight, _THEME_GAMES_SHOWN)}")
    return Check(
        name=f"{system} ({item}s' own themes)", status=Status.WARN if bad else Status.INFO,
        detail="; ".join(parts),
        fix=(f"In Theme.xml in each one's {themes}\\<{item}>.zip, give <video> its video's shape on screen, "
             f'w x {sx:.4g} : h x {sy:.4g} = video width : height, with forceaspect="both"'),
    ), checked, len(bad), len(slight), blind


def _main_theme_no_video_node(config: Config, system: str, screen: "tuple[int, int]", theme: Path,
                              games: int, files: "list[str]") -> Check:
    """The WARN for a wheel's main theme (or the Main Menu's), *theme*,
    whose ``Theme.xml`` has no ``<video>``: HyperSpin shows none of the
    videos or stills of the *games* (how many) that use it.  *files* are
    those clips' names in the wheel's video folder, read for their shape."""
    sx, sy = _theme_scale(screen)
    item = "wheel" if system == "Main Menu" else "game"
    shapes = _video_shapes(_hs_video_folder(config, system), files, system)
    usual = f"; its videos are {_shape_text(shapes[len(shapes) // 2][0])}" if shapes else ""
    one = games == 1
    return Check(
        name=system, status=Status.WARN,
        detail=(f"its theme has no <video> element, so HyperSpin shows no video or still with it, though "
                f"{games:,} {item}{'' if one else 's'} that use{'s' if one else ''} it "
                f"{'has' if one else 'have'} one"),
        fix=(f"Add a <video> box to Theme.xml in {theme}, the videos' shape on screen "
             f'(w x {sx:.4g} : h x {sy:.4g} = video width : height{usual}), with forceaspect="both"; '
             f"x and y are the box's center on the {_THEME_CANVAS[0]}x{_THEME_CANVAS[1]} canvas. "
             "Or use a theme made for this system"),
    )


def _own_themes_no_video_node(system: str, screen: "tuple[int, int]", themes: Path, blind: "list[str]",
                              total: int) -> Check:
    """The INFO naming the games (quoted, *blind*) of *total* with their own
    theme and a clip whose theme has no ``<video>``, so their clip never
    shows.  An INFO, not a WARN: a game's own theme may be made without a
    video on purpose."""
    sx, sy = _theme_scale(screen)
    menu = system == "Main Menu"
    item = "wheel" if menu else "game"
    n = len(blind)
    whose = f"{item}'s own theme" if total == 1 else f"{item}s' own themes"
    return Check(
        name=f"{system} ({item}s' own themes with no video box)", status=Status.INFO,
        detail=(f"{n:,} of {total:,} {whose} {'has' if n == 1 else 'have'} no <video> element, so "
                f"{'its video or still never shows' if n == 1 else 'their videos or stills never show'}: "
                f"{_some(blind, _THEME_GAMES_SHOWN)}"),
        fix=(f"Add a <video> box to Theme.xml in each one's {themes}\\<{item}>.zip, its video's shape on screen "
             f'(w x {sx:.4g} : h x {sy:.4g} = video width : height), with forceaspect="both", or take that zip '
             f"out of Themes so the {item} uses the {'Main Menu' if menu else 'wheel'}'s theme. "
             "A theme made without a video on purpose can stay as it is"),
    )


def _unreadable_themes_node(system: str, unreadable: "dict[Path, str]") -> Check:
    """The WARN naming *system*'s theme zips that can't be read."""
    n = len(unreadable)
    zips = [f"{path.name} ({why})" for path, why in sorted(unreadable.items())]
    return Check(
        name=f"{system} (damaged themes)", status=Status.WARN,
        detail=(f"{n:,} theme zip{'s' if n != 1 else ''} can't be read, so {'they were' if n != 1 else 'it was'}n't "
                f"checked: {_some(zips, _THEME_GAMES_SHOWN)}"),
        fix=f"Put a good copy of {'each' if n != 1 else 'it'} in {next(iter(unreadable)).parent}",
    )


def _hs_clone_parents(system: str, databases_dir: Path) -> "dict[str, str]":
    """``{clone name.lower(): parent name.lower()}`` from a wheel's database;
    {} when it can't be read."""
    try:
        games = read_games(system, databases_dir).games
    except Exception:  # noqa: BLE001 — DB integrity is check_databases' job
        return {}
    parents = {}
    for name, game in games.items():
        parent = (game.cloneof or "").strip().lower()
        if parent and parent != name.lower():
            parents[name.lower()] = parent
    return parents


def _wheel_theme_nodes(config: Config, view: "_HsWheelView", screen: "tuple[int, int]") -> dict:
    """One wheel (or the Main Menu, whose games are the wheels) for
    :func:`check_theme_video_shape`: ``main`` (the main theme's node, or
    None) and ``main_why`` (see :func:`_main_theme_shape`), ``games`` (the
    games' own themes' node, or None), ``games_checked``, ``games_bad``,
    ``games_slight``, ``unused`` (True when no game on the wheel uses
    its main theme, so it isn't judged), and for themes with no ``<video>``
    at all: ``blind`` (their nodes), ``blind_main`` (1 for the main theme),
    ``blind_games`` (games' own themes) and ``unseen`` (games whose video or
    still isn't shown because of it).  ``unreadable`` maps each theme zip that
    can't be read to what went wrong."""
    system = view.system
    themes = config.media_dir / system / "Themes"
    out = {"main": None, "main_why": "", "games": None, "games_checked": 0, "games_bad": 0, "games_slight": 0,
           "unused": False, "blind": [], "blind_main": 0, "blind_games": 0, "unseen": 0, "unreadable": {}}

    def judge_main(files: "list[str]", games: int) -> None:
        found = _main_theme_shape(config, system, screen, files)
        if found:
            out["main"], out["main_why"] = found
            return
        theme = _default_theme_zip(themes)
        if theme is not None and _theme_has_no_video(theme, out["unreadable"]) and games:
            out["blind"].append(_main_theme_no_video_node(config, system, screen, theme, games, files))
            out["blind_main"], out["unseen"] = 1, games

    if not view.listed:
        # No readable database: judge the main theme by all the wheel's videos.
        clips = list(_hs_game_videos(_hs_video_folder(config, system)).values())
        judge_main(clips, len(clips))
        return out
    zips = _theme_zips(themes)
    folder = _hs_video_folder(config, system)
    videos = _hs_game_videos(folder)
    opts = _read_rl_ini(view.ini).get("themes", {})
    parent_themes = opts.get("use_parent_themes", "").strip().lower() == "true"
    parent_vids = opts.get("use_parent_vids", "").strip().lower() == "true"
    parents = _hs_clone_parents(system, config.databases_dir) if parent_themes or parent_vids else {}
    on_main, main_games, main_files, own = 0, 0, set(), []
    for name, _desc in view.shown():
        key = name.lower()
        parent = parents.get(key.strip(), "")
        # A game's own Themes\<game>.zip, else (use_parent_themes) its parent's,
        # else the main theme; its own video, else (use_parent_vids) its parent's.
        theme = zips.get(key) if key != "default" else None
        if theme is None and parent_themes and parent and parent != "default":
            theme = zips.get(parent)
        video = videos.get(key) or (videos.get(parent) if parent_vids and parent else None)
        if theme is None:
            on_main += 1
            if video:
                main_games += 1
                main_files.add(video)
        elif video:
            own.append((name, theme, video))
    if on_main:
        judge_main(sorted(main_files), main_games)
    elif "default" in zips and _theme_box_size(_theme_video_box(zips["default"])):
        out["unused"] = True
    if own:
        out["games"], out["games_checked"], out["games_bad"], out["games_slight"], blind = _game_themes_node(
            system, screen, themes, folder, own, out["unreadable"])
        if blind:
            out["blind"].append(_own_themes_no_video_node(system, screen, themes, blind, len(own)))
            out["blind_games"] = len(blind)
            out["unseen"] += len(blind)
    return out


def check_theme_video_shape(config: Config) -> Check:
    """Themes, the Main Menu's, a wheel's or a game's own, that stretch videos out of shape or show none.

    A HyperSpin 1.5 theme is laid out on a 1024x768 canvas that is stretched
    to the screen (``[Resolution]`` in ``Settings\\Settings.ini``): on a
    1920x1080 screen one unit is 1.875 pixels across and 1.406 down.  With
    ``forceaspect="both"``, ``"none"`` or ``"horizontal"`` the video fills
    its ``<video>`` box, ``w`` by ``h``, whatever the clip's own shape, so a
    box that isn't the videos' shape *on screen* pulls every clip wider or
    taller: a basic full-screen theme turns 4:3 videos into 16:9 ones, and
    tall two-screen handheld clips (DS, 3DS) into wide smears.  With no
    ``forceaspect`` the clip keeps its own shape on the canvas, which the
    screen then stretches: every clip 1.33x too wide on a 16:9 screen,
    whatever the box.  Other ``forceaspect`` values aren't judged.

    For the Main Menu and each visible wheel on it, for the games HyperSpin
    puts on it (from its database; the Main Menu's are the wheels), the
    theme each one plays its video in: its own
    ``Media\\<System>\\Themes\\<game>.zip``, else its parent's with
    ``use_parent_themes=true``, else the main theme ``Default.zip``.  A
    game's clip is its video, else the ``.png`` still in its Video slot,
    which HyperSpin shows in the same box.  Sizes are read from the files'
    headers (MP4 / M4V / MOV track header with its pixel shape, FLV
    ``onMetaData``, PNG; no ffprobe), and a picture at a console's own pixel
    grid (a 304x224 MAME snap, a 320x200 computer screen) counts as the
    4:3 (or 3:4) it was made for.  Only the root ``Theme.xml`` of a theme is
    read, as HyperSpin does, unless the zip has none there.

    * the main theme against the median shape of up to 25 clips of the
      games that use it; not at all when every game has its own theme, as
      nobody sees it then.  INFO when the usual shape fits but some of the
      clips read are another shape: one box can't fit both, so those games
      need their own copy of the theme with a box of their shape;
    * each game's own theme against that game's clip, with the games whose
      theme stretches theirs named per wheel.

    A WARN when clips play 10% or more too wide or too tall; an INFO lists
    those 5-9% out.  Games with no readable clip are skipped; with no
    readable database the main theme is judged by all the wheel's clips.

    A theme whose ``Theme.xml`` has no ``<video>`` element (one inside an
    XML comment doesn't count) shows no video or still at all.  A main
    theme like that is a WARN when games with a video or still use it,
    which then never shows (a whole wheel's, or the Main Menu's); games'
    own themes like that are listed per wheel as an INFO, as a game's own
    theme may be made without a video on purpose.  A theme zip that can't be
    read is a WARN naming it; the others are still checked.  Diagnosis only.
    """
    name = "Theme video shape"
    views = _hs_wheel_views(config)
    if views is None:
        return Check(name=name, status=Status.INFO,
                     detail="hyperspin_dir or its Main Menu not found; skipping")
    from .display_mode import hyperspin_resolution

    screen = hyperspin_resolution(config)
    if screen is None:
        return Check(name=name, status=Status.INFO,
                     detail=("no [Resolution] Width / Height in HyperSpin's Settings\\Settings.ini, "
                             "so how far themes are stretched isn't known; skipping"))
    parent = Check(name=name, status=Status.OK)
    # [checked, stretching 10% or more] per kind of theme; the Main Menu's
    # main theme and its wheels' own themes are all "Main Menu" themes.
    kinds = {"Main Menu theme": [0, 0], "wheel theme": [0, 0], "game theme": [0, 0]}
    # Themes with no <video> at all, per kind, and the clips they don't show.
    blind = {"Main Menu theme": 0, "wheel theme": 0, "game theme": 0}
    mixed = slight = unused = unseen = unreadable = 0
    for view in views:
        menu = view.system == "Main Menu"
        found = _wheel_theme_nodes(config, view, screen)
        main = found["main"]
        if main is not None:
            tally = kinds["Main Menu theme" if menu else "wheel theme"]
            tally[0] += 1
            tally[1] += main.status == Status.WARN
            mixed += found["main_why"] == "odd"
            slight += found["main_why"] == "slight"
            if main.status != Status.OK:
                parent.children.append(main)
        parent.children.extend(found["blind"])
        blind["Main Menu theme" if menu else "wheel theme"] += found["blind_main"]
        blind["Main Menu theme" if menu else "game theme"] += found["blind_games"]
        unseen += found["unseen"]
        if found["games"] is not None:
            parent.children.append(found["games"])
        if found["unreadable"]:
            parent.children.append(_unreadable_themes_node(view.system, found["unreadable"]))
            unreadable += len(found["unreadable"])
        tally = kinds["Main Menu theme" if menu else "game theme"]
        tally[0] += found["games_checked"]
        tally[1] += found["games_bad"]
        slight += found["games_slight"]
        if not menu:
            unused += found["unused"]

    def listed(parts: "list[str]") -> str:
        return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]

    counts = [(n, bad, what) for what, (n, bad) in kinds.items() if n]
    bad_total = sum(bad for _n, bad, _what in counts)
    no_box = [(n, what) for what, n in blind.items() if n]
    if bad_total:
        one = len(counts) == 1 and bad_total == 1
        parent.detail = (listed([f"{bad:,} of {n:,} {what}{'s' if n != 1 else ''}" for n, bad, what in counts])
                         + f" checked stretch{'es' if one else ''} the videos out of shape")
    elif counts:
        one = len(counts) == 1 and counts[0][0] == 1
        fits = (f"{'is' if one else 'are'} within {_THEME_WARN_OFF}% of" if slight
                else ("matches" if one else "match"))
        parent.detail = ("the video box of "
                         + listed([f"{n:,} {what}{'s' if n != 1 else ''}" for n, _bad, what in counts])
                         + f" {fits} the videos' shape")
    elif not no_box:
        parent.detail = "no theme with a video box to judge and readable videos or stills to check"
    if no_box:
        # The worst news first: videos that never show at all.
        one = sum(n for n, _what in no_box) == 1
        lost = "video or still isn't" if unseen == 1 else "videos or stills aren't"
        said = (listed([f"{n:,} {what}{'s' if n != 1 else ''}" for n, what in no_box])
                + f" {'has' if one else 'have'} no video box, so {unseen:,} {lost} shown")
        parent.detail = f"{said}; {parent.detail}" if parent.detail else said
    if slight:
        parent.detail += (f"; {slight} theme{'s' if slight != 1 else ''} show{'s' if slight == 1 else ''} the videos "
                          f"a little out of shape ({_THEME_SLIGHT_OFF}-{_THEME_WARN_OFF - 1}%)")
    if mixed:
        parent.detail += (f"; {mixed} wheel theme{'s' if mixed != 1 else ''} also stretch{'es' if mixed == 1 else ''} "
                          "the videos of another shape than most")
    if unused:
        parent.detail += (f"; {unused} wheel theme{'s' if unused != 1 else ''} that no game uses "
                          f"(each has its own) {'was' if unused == 1 else 'were'} skipped")
    if unreadable:
        parent.detail += f"; {unreadable:,} theme zip{'s' if unreadable != 1 else ''} can't be read"
    parent.status = _worst(c.status for c in parent.children)
    return parent


def _unplayed_note(scan) -> str:
    """The end of a video check's detail for the videos *scan* left out,
    each beside an ``.flv`` of its name that HyperSpin plays instead; ""
    when none."""
    n = len(scan.unplayed)
    return f"; {n:,} left out, as HyperSpin plays the .flv of the same name" if n else ""


class _VideoScan:
    """Every wheel's videos (:func:`spindoctor.videoflags.find_videos`),
    read once per run for the three checks that judge them."""

    def __init__(self, config: Config):
        self.config = config
        self._scan: Optional[Scan] = None

    def read(self) -> Scan:
        from .videoflags import find_videos, video_folders

        if self._scan is None:
            self._scan = find_videos(video_folders(Path(self.config.media_dir)))
        return self._scan

    def heads(self) -> Heads:
        """How each video read so far starts."""
        return self._scan.heads if self._scan is not None else Heads()


def check_black_videos(config: Config, videos: Optional[_VideoScan] = None) -> Check:
    """Videos HyperSpin shows black while their sound plays.

    HyperSpin's player shows an H.264 video black when its header sets
    ``constraint_set5``, a flag reserved in older H.264 (some scraped videos
    set it; :mod:`spindoctor.videoflags`).  Every ``Media\\<wheel>\\Video``
    folder, the Main Menu's too, is read (a few header bytes per MP4 / M4V /
    MOV / FLV, no ffmpeg): a WARN per wheel with such videos, naming up to
    three.  A video beside an ``.flv`` of its name is left out (counted):
    HyperSpin plays the ``.flv``.  ``check-videos --apply`` clears the flag
    without re-encoding.  Diagnosis only.
    """
    name = "Black videos"
    if not config.hyperspin_dir or not Path(config.media_dir).is_dir():
        return Check(name=name, status=Status.INFO, detail="HyperSpin's Media folder not found; skipping")
    scan = (videos or _VideoScan(config)).read()
    if not scan.black:
        return Check(name=name, status=Status.OK,
                     detail=(f"{scan.read:,} video{'s' if scan.read != 1 else ''} read, none with the H.264 "
                             f"flag HyperSpin shows black{_unplayed_note(scan)}"))
    by_wheel: dict[str, list[str]] = {}
    for video in scan.black:
        by_wheel.setdefault(video.system, []).append(video.path.name)
    n = len(scan.black)
    parent = Check(name=name, status=Status.WARN,
                   detail=(f"{n} of {scan.read:,} videos play black in HyperSpin, sound only (their H.264 "
                           f"header sets constraint_set5), on {len(by_wheel)} wheel{'s' if len(by_wheel) != 1 else ''}"
                           f"{_unplayed_note(scan)}"),
                   fix="spindoctor check-videos --all --apply")
    for system, files in by_wheel.items():
        more = f" and {len(files) - 3} more" if len(files) > 3 else ""
        parent.children.append(Check(
            name=system, status=Status.WARN,
            detail=f"{len(files)} black: {', '.join(files[:3])}{more}",
            fix=f'spindoctor check-videos -s "{system}" --apply'))
    return parent


def check_video_formats(config: Config, videos: Optional[_VideoScan] = None) -> Check:
    """Videos whose picture HyperSpin can't play: an MP4 that isn't H.264.

    HyperSpin's Flash player plays no other picture in an MP4: MPEG-4 Part 2
    (older clips), HEVC, AV1, VP9 and so on.  Every ``Media\\<wheel>\\Video``
    folder, the Main Menu's too, is read (the first video track's codec,
    from the MP4 / M4V / MOV headers, no ffmpeg): a WARN per wheel with such
    videos, with their codecs, naming up to three.  A video beside an
    ``.flv`` of its name is left out (counted): HyperSpin plays the ``.flv``.
    ``check-videos --apply`` re-encodes them to H.264.  Diagnosis only.
    """
    name = "Video formats"
    if not config.hyperspin_dir or not Path(config.media_dir).is_dir():
        return Check(name=name, status=Status.INFO, detail="HyperSpin's Media folder not found; skipping")
    scan = (videos or _VideoScan(config)).read()
    if not scan.other:
        return Check(name=name, status=Status.OK,
                     detail=(f"{scan.read:,} video{'s' if scan.read != 1 else ''} read, none with a picture "
                             f"HyperSpin can't play{_unplayed_note(scan)}"))
    wheels = scan.other_by_wheel()
    parent = Check(name=name, status=Status.WARN,
                   detail=(f"{len(scan.other)} of {scan.read:,} videos have a picture HyperSpin can't play (it "
                           f"isn't H.264), on {len(wheels)} wheel{'s' if len(wheels) != 1 else ''}"
                           f"{_unplayed_note(scan)}"),
                   fix="spindoctor check-videos --all --apply")
    for system, found in wheels.items():
        parent.children.append(Check(
            name=system, status=Status.WARN, detail=f"{len(found)} HyperSpin can't play {_codecs_and_names(found)}",
            fix=f'spindoctor check-videos -s "{system}" --apply'))
    return parent


def _codecs_and_names(videos: list) -> str:
    """``(2 MP3, 1 AC-3): a.mp4, b.mp4, c.mp4 and 1 more`` for one wheel's
    videos of a :class:`spindoctor.videoflags.Scan`."""
    codecs: dict[str, int] = {}
    for video in videos:
        codecs[video.codec] = codecs.get(video.codec, 0) + 1
    counts = ", ".join(f"{count} {codec}" for codec, count in codecs.items())
    more = f" and {len(videos) - 3} more" if len(videos) > 3 else ""
    return f"({counts}): {', '.join(video.path.name for video in videos[:3])}{more}"


def check_silent_videos(config: Config, videos: Optional[_VideoScan] = None) -> Check:
    """Videos HyperSpin plays silent: an MP4 whose sound isn't AAC.

    HyperSpin's player plays MP3 sound inside an MP4 silent (on Windows 10
    too), and SpinDoctor treats every sound but AAC the same way, as
    ``fetch-media``'s own conversion does.  Every ``Media\\<wheel>\\Video``
    folder, the Main Menu's too, is read (the first sound track's codec,
    from the MP4 / M4V / MOV headers, no ffmpeg): a WARN per wheel with such
    videos, with their codecs, naming up to three.  A video beside an
    ``.flv`` of its name is left out (counted): HyperSpin plays the ``.flv``.
    ``check-videos --apply`` converts the sound to AAC, the picture copied.
    Diagnosis only.
    """
    name = "Silent videos"
    if not config.hyperspin_dir or not Path(config.media_dir).is_dir():
        return Check(name=name, status=Status.INFO, detail="HyperSpin's Media folder not found; skipping")
    scan = (videos or _VideoScan(config)).read()
    if not scan.silent:
        return Check(name=name, status=Status.OK,
                     detail=(f"{scan.read:,} video{'s' if scan.read != 1 else ''} read, none with sound "
                             f"HyperSpin can't play{_unplayed_note(scan)}"))
    wheels = scan.silent_by_wheel()
    n = len(scan.silent)
    parent = Check(name=name, status=Status.WARN,
                   detail=(f"{n} of {scan.read:,} videos play silent in HyperSpin (their sound isn't AAC), "
                           f"on {len(wheels)} wheel{'s' if len(wheels) != 1 else ''}{_unplayed_note(scan)}"),
                   fix="spindoctor check-videos --all --apply")
    for system, found in wheels.items():
        parent.children.append(Check(
            name=system, status=Status.WARN, detail=f"{len(found)} silent {_codecs_and_names(found)}",
            fix=f'spindoctor check-videos -s "{system}" --apply'))
    return parent


def check_lightguns(config: Config) -> Check:
    """Verify DemulShooter wiring for every system marked ``lightgun: true``.

    A system flagged for lightgun support runs a light-gun game — but if the
    RocketLauncher `Pre_Launch_App` DemulShooter wiring is missing, the game
    launches with no aiming device attached, and a missing `Post_Launch_App`
    teardown leaves DemulShooter running and can break the next launch.  These
    are silent failures the user only notices mid-game, so they belong in doctor.

    A system whose RocketLauncher User Functions start the gun software
    (``Lightgun.exe`` or DemulShooter) for the system or its emulators is
    wired too, and passes; one where only some games' files do is INFO.  So is
    one that uses RocketLauncher's own ``DemulShooterEnabled`` switch.

    Diagnosis only — wiring a system needs a DemulShooter path and a `-target`
    choice, so there is no safe blanket auto-fix; each finding names the exact
    ``lightgun configure`` command instead.  A system DemulShooter has no
    target for (MAME, Supermodel, Dreamcast) needs no hook: INFO with how its
    emulator reads the guns.  A hook with a ``-target`` DemulShooter doesn't
    know is a WARN: one older releases wrote by default (``mame``,
    ``supermodel``, ``dolphin``), or a mistyped one.
    """
    from .lightgun import (
        DEMULSHOOTER_X64_TARGETS, DEMULSHOOTER_X86_TARGETS, RETIRED_DEFAULT_TARGETS,
        audit_system_wiring, demulshooter_switch, guess_demulshooter_target,
        index_user_functions, no_demulshooter_reason, similar_target,
    )

    def configure(system: str, target: Optional[str]) -> str:
        """The command that wires *system*, which needs a target when its name gives none."""
        if not (target or guess_demulshooter_target(system) or no_demulshooter_reason(system)):
            target = "<target>"
        return (f'spindoctor lightgun configure --system "{system}"'
                + (f" --target {target}" if target else "") + " --apply")

    systems = config.lightgun_systems()
    if not systems:
        return Check(
            name="Lightguns", status=Status.INFO,
            detail="no systems marked lightgun",
        )

    parent = Check(name="Lightguns", status=Status.OK)

    # demulshooter_path override, if set, must point at a real file.
    if config.demulshooter_path:
        p = Path(config.demulshooter_path)
        if not p.exists():
            parent.children.append(Check(
                name="demulshooter_path", status=Status.WARN,
                detail=f"configured but missing: {p}",
                fix="spindoctor config set demulshooter_path <path-to-DemulShooter.exe>",
            ))

    if not config.rocketlauncher_dir:
        parent.children.append(Check(
            name="wiring", status=Status.INFO,
            detail="rocketlauncher_dir not configured; can't check wiring",
        ))
        parent.status = _worst(c.status for c in parent.children)
        return parent

    # List the User Functions folder once, not once per system.
    user_functions = index_user_functions(Path(config.rocketlauncher_dir))
    for system in systems:
        node = Check(name=system, status=Status.OK)
        switch = None
        try:
            status = audit_system_wiring(system, config, user_functions=user_functions)
            if status is not None and not (status.is_wired or status.wired_via_user_functions):
                switch = demulshooter_switch(Path(config.rocketlauncher_dir), system)
        except OSError as e:
            node.status = Status.INFO
            node.detail = f"unreadable: {e}"
            parent.children.append(node)
            continue
        if status is not None and not status.is_wired and status.wired_via_user_functions:
            where = status.user_functions_where()
            if status.user_functions_system_wide:
                node.detail = f"wired via User Functions ({where})"
            elif status.user_functions:
                node.status = Status.INFO
                node.detail = (f"wired via User Functions for some emulators only ({where}); "
                               "its other games may run with no gun")
            else:
                n = len(status.user_functions_games)
                node.status = Status.INFO
                node.detail = (f"wired via User Functions for {n} game{'s' if n != 1 else ''} "
                               f"only ({where}); its other games may run with no gun")
        elif switch is not None:
            every_game, where = switch
            node.status = Status.OK if every_game else Status.INFO
            node.detail = ("RocketLauncher starts DemulShooter itself "
                           + (f"(DemulShooterEnabled in {where})" if every_game else
                              f"for some games only (DemulShooterEnabled in {where}); "
                              "its other games may run with no gun"))
        elif (status is None or not status.is_wired) and no_demulshooter_reason(system):
            # configure would refuse: the emulator reads the guns itself.
            node.status = Status.INFO
            node.detail = ("DemulShooter has no target for it, so it needs no hook. "
                           + no_demulshooter_reason(system))
        elif status is None or not status.is_wired:
            node.status = Status.FAIL
            node.detail = ("marked lightgun but no DemulShooter Pre_Launch_App or User "
                           "Functions gun wiring — game runs with no gun")
            node.fix = configure(system, None)
            if "<target>" in node.fix:
                node.detail += ("; SpinDoctor can't tell its DemulShooter target from the name "
                                "(docs/lightgun.md lists them)")
        else:
            typed = (status.target or "").lower()
            known = typed in DEMULSHOOTER_X86_TARGETS | DEMULSHOOTER_X64_TARGETS
            retired = typed in RETIRED_DEFAULT_TARGETS
            use = typed if known else RETIRED_DEFAULT_TARGETS[typed] if retired else similar_target(typed)
            if status.post_launch is None:
                node.children.append(Check(
                    name="teardown", status=Status.WARN,
                    detail="no DemulShooter Post_Launch_App — DemulShooter may keep running after exit",
                    fix=configure(system, use),
                ))
            if status.target is None:
                node.children.append(Check(
                    name="target", status=Status.INFO,
                    detail="wired, but -target could not be parsed",
                ))
            elif retired:
                node.children.append(Check(
                    name="target", status=Status.WARN,
                    detail=(f"-target {status.target} isn't a DemulShooter target: "
                            "DemulShooter exits at start"
                            + (f"; use {use}" if use
                               else "; the emulator reads light guns itself")),
                    fix=(configure(system, use) if use
                         else "Remove the DemulShooter Pre_Launch_App and "
                              f"Post_Launch_App from {status.ini_path}"),
                ))
            elif not known:
                node.children.append(Check(
                    name="target", status=Status.WARN,
                    detail=(f"-target {status.target} isn't a target SpinDoctor knows, and DemulShooter "
                            "exits at start on one it doesn't know"
                            + (f"; did you mean {use}?" if use else " (docs/lightgun.md lists them)")),
                    fix=configure(system, use),
                ))
            else:
                node.children.append(Check(
                    name="target", status=Status.OK, detail=f"-target {status.target}",
                ))
            if "demulshooter" in status.user_functions_programs:
                node.children.append(Check(
                    name="user functions", status=Status.INFO,
                    detail=(f"User Functions also start DemulShooter "
                            f"({status.user_functions_where()}) — it may run twice"),
                ))
            node.status = _worst(c.status for c in node.children)
        parent.children.append(node)

    parent.status = _worst(c.status for c in parent.children)
    return parent


def check_user_functions(config: Config) -> Check:
    """Programs started from RocketLauncher User Functions.

    Two mistakes in the AHK files RocketLauncher runs around a launch only
    show when someone plays: a ``Run`` line naming a program that isn't there
    (AutoHotkey stops with "Failed attempt to launch program or document"),
    and a key mapper (JoyToKey, Xpadder, antimicro) left running in HyperSpin
    after the game, where it doubles every pad press that DS4Windows Auto
    Profiles or another mapper also turn into keys.  Both are a WARN naming
    the file and line (see :mod:`spindoctor.rl_user_functions`).

    A file nothing a player can reach would run is listed as INFO: a wheel
    that's hidden or not on the Main Menu, a game that isn't on its wheel, or
    an emulator no visible wheel launches with.  Diagnosis only.
    """
    from .lightgun import emulator_systems as map_emulator_systems, index_user_functions
    from .rl_user_functions import scan_user_functions

    if not config.rocketlauncher_dir:
        return Check(name="User Functions", status=Status.INFO,
                     detail="rocketlauncher_dir not configured; skipping")
    rl = Path(config.rocketlauncher_dir)
    index = index_user_functions(rl)
    if not index.files:
        return Check(name="User Functions", status=Status.OK,
                     detail="no User Functions files")

    mm_path = Path(config.hyperspin_dir) / "Databases" / "Main Menu" / "Main Menu.xml"
    wheels = {w.lower(): w for w in _main_menu_wheels(mm_path)}
    hidden = {w.lower() for w in _hidden_main_menu_wheels(mm_path)}
    emulator_systems = map_emulator_systems(rl, wheels.values())

    wheel_games: dict[str, set[str]] = {}

    def unreachable(key: str) -> str:
        """Why nothing a player can reach runs the file at *key*, or ``""``."""
        if not wheels:
            return ""  # no Main Menu to tell by
        parts = key.split("/")
        if parts == ["global.ahk"]:
            return ""
        if parts[0] == "emulators":
            users = emulator_systems.get(parts[1][:-4], set())
            if not users:
                return "no wheel on the Main Menu uses this emulator"
            return "" if users - hidden else "only hidden wheels use this emulator"
        system = parts[0][:-4] if len(parts) == 1 else parts[0]
        if system not in wheels:
            return "not on the Main Menu"
        if system in hidden:
            return "hidden on the Main Menu"
        if len(parts) == 2:
            if system not in wheel_games:
                games, _ = _wheel_games(wheels[system], config.databases_dir)
                wheel_games[system] = {g.lower() for g in games}
            if wheel_games[system] and parts[1][:-4] not in wheel_games[system]:
                return f"not on the {wheels[system]} wheel"
        return ""

    findings = scan_user_functions(index, emulator_systems)
    parent = Check(name="User Functions", status=Status.OK)
    for key, items in findings.items():
        node = Check(name=index.label(key), status=Status.WARN,
                     detail="; ".join(f.text for f in items),
                     fix=" / ".join(dict.fromkeys(f.fix for f in items)))
        why = unreachable(key)
        if why:
            node.name += f" ({why})"
            _cap_at_info(node)
        parent.children.append(node)

    n = len(index.files)
    warned = sum(1 for c in parent.children if c.status == Status.WARN)
    if not parent.children:
        parent.detail = (f"{n} file{'s' if n != 1 else ''}: no missing programs, "
                         "no key mapper left running")
    elif warned:
        parent.detail = f"{warned} of {n} files need a look"
    else:
        parent.detail = (f"{len(parent.children)} of {n} files have findings, all on "
                         "wheels, games or emulators players can't reach")
    parent.status = _worst(c.status for c in parent.children)
    return parent


def check_keymapper_hotkeys(config: Config) -> Check:
    """Hotkeys in AHK keymapper profiles that RocketLauncher's menus switch off.

    RocketLauncher assigns its navigation keys with AutoHotkey's ``Hotkey``
    command, in the script an Internal keymapper profile is appended to.  That
    replaces a plain ``w::`` or ``~w::`` in the profile, so it never fires,
    while ``*w::`` and remaps (``w::c``) still do.  Each such hotkey on a
    navigation key is a WARN, with the line and the setting it clashes with
    (see :mod:`spindoctor.keymapper_hotkeys`).  Wheels that are hidden or not
    on the Main Menu are INFO.  Diagnosis only.
    """
    from .keymapper_hotkeys import scan_profiles

    name = "Keymapper hotkeys"
    if not config.rocketlauncher_dir:
        return Check(name=name, status=Status.INFO,
                     detail="rocketlauncher_dir not configured; skipping")
    found, checked = scan_profiles(config)
    if not checked:
        return Check(name=name, status=Status.INFO,
                     detail="no AHK keymapper profiles that RocketLauncher's Internal method would load")
    if not found:
        return Check(name=name, status=Status.OK,
                     detail="no plain hotkeys on RocketLauncher's navigation keys")

    mm_path = Path(config.hyperspin_dir) / "Databases" / "Main Menu" / "Main Menu.xml"
    wheels = {w.lower() for w in _main_menu_wheels(mm_path)}
    hidden = {w.lower() for w in _hidden_main_menu_wheels(mm_path)}
    by_system: dict[str, list] = {}
    for system, path, hits in found:
        by_system.setdefault(system, []).append((path, hits))
    parent = Check(name=name, status=Status.OK)
    for system, profiles in by_system.items():
        listed = [f"{path.name} line {h.hotkey.line} {h.hotkey.text.split('::')[0]}:: is {h.setting} = {h.value}"
                  for path, hits in profiles for h in hits]
        key = profiles[0][1][0].hotkey.key
        node = Check(name=system, status=Status.WARN,
                     detail=f"{len(profiles)} profile{'s' if len(profiles) != 1 else ''}: {_some(listed)}",
                     fix=(f"In {profiles[0][0].parent}, start each of these with * "
                          f"({key}:: becomes *{key}::), or make it a remap"))
        if wheels and system.lower() != "_default" and (system.lower() not in wheels or system.lower() in hidden):
            node.name += " (wheel hidden or not on the Main Menu)"
            _cap_at_info(node)
        parent.children.append(node)
    warned = sum(1 for c in parent.children if c.status == Status.WARN)
    parent.detail = (f"{warned} wheel{'s' if warned != 1 else ''} with hotkeys RocketLauncher switches off"
                     if warned else "only hidden wheels have hotkeys RocketLauncher switches off")
    parent.status = _worst(c.status for c in parent.children)
    return parent


def _lines(numbers: tuple[int, ...]) -> str:
    """``(3, 9)`` -> ``"3 and 9"``; ``(3, 9, 12)`` -> ``"3, 9 and 12"``."""
    text = [str(n) for n in numbers]
    return text[0] if len(text) == 1 else ", ".join(text[:-1]) + " and " + text[-1]


def check_keymapper_profiles(config: Config) -> Check:
    """AHK keymapper profiles that stop a launch, or that never load.

    RocketLauncher loads the first of ``Profiles\\AHK\\<System>\\<game>.ahk``,
    ``<System>\\<emulator>.ahk``, ``<System>.ahk`` and ``_Default.ahk`` (see
    :mod:`spindoctor.keymapper_profiles`).  A profile that defines the same
    hotkey twice under one ``#If`` condition makes AutoHotkey refuse the whole
    script: with the Internal method that is the game's launch script, so
    RocketLauncher waits for ever, the error box behind the frontend (FAIL);
    with External, the profile doesn't load (WARN).  A profile whose folder
    names no wheel, or whose file names no game or emulator on its wheel,
    never loads (WARN).  Emulator profiles no game uses yet, wheels whose AHK
    keymapper is off and files in subfolders are INFO, and so is anything only
    hidden wheels reach.  Names are checked against the HyperSpin Main Menu and
    databases; without them only the hotkeys are.  Diagnosis only.
    """
    from .keymapper_hotkeys import _NOT_FOR_GAMES
    from .keymapper_profiles import SystemIndex, ahk_method, duplicate_hotkeys, profile_tree, unloaded_profiles
    from .ledblinky_profiles import RocketLauncherIndex

    name = "Keymapper profiles"
    if not config.rocketlauncher_dir:
        return Check(name=name, status=Status.INFO,
                     detail="rocketlauncher_dir not configured; skipping")
    rl = RocketLauncherIndex(config)
    tree = profile_tree(rl.ahk_dir)
    profiles = tree.all()
    if not profiles and not tree.deeper:
        return Check(name=name, status=Status.INFO, detail=f"no AHK keymapper profiles in {rl.ahk_dir}")

    mm_path = Path(config.hyperspin_dir) / "Databases" / "Main Menu" / "Main Menu.xml"
    wheels = _main_menu_wheels(mm_path) if config.hyperspin_dir else []
    index = SystemIndex(rl.settings, Path(config.databases_dir) if wheels else None, wheels,
                        _hidden_main_menu_wheels(mm_path) if wheels else set())
    methods: dict[str, str] = {}

    def ahk_on(key: str) -> bool:
        if key not in methods:
            methods[key] = ahk_method(rl.settings, index.systems.get(key, key))
        return methods[key] in ("internal", "external")

    unloaded = (unloaded_profiles(tree, index.systems, index.reachable, index.names_of, ahk_on, index.wheel_games)
                if wheels else [])
    never = {p for u in unloaded for p in u.paths}

    parent = Check(name=name, status=Status.OK)
    stopped = unreadable = 0
    for path in profiles:
        try:
            found = duplicate_hotkeys(_read_windows_text(path))
        except OSError as e:
            unreadable += 1
            parent.children.append(Check(name=path.name, status=Status.INFO, detail=f"unreadable: {e}"))
            continue
        if not found:
            continue
        top = path.parent == rl.ahk_dir
        system = path.stem if top else path.parent.name
        listed = _some([f"{d.hotkey} on lines {_lines(d.lines)}" for d in found])
        node = Check(name=path.name if top else f"{system}\\{path.name}", status=Status.FAIL,
                     fix=(f"In {path}, keep one definition of each (delete or merge the others), "
                          "or put each under its own #If condition"))
        method = "external" if top and system.lower() in _NOT_FOR_GAMES else ahk_method(rl.settings, system)
        if path in never or method not in ("internal", "external"):
            node.detail = f"{listed}: AutoHotkey would refuse it, but it doesn't load now"
            node.status = Status.INFO
        elif method == "internal":
            node.detail = (f"{listed}: AutoHotkey refuses a script that defines a hotkey twice (\"Duplicate hotkey\"), "
                           "and this profile is appended to the launch script, so RocketLauncher waits for ever "
                           "with the error box behind the frontend")
        else:
            node.detail = (f"{listed}: AutoHotkey refuses a script that defines a hotkey twice "
                           "(\"Duplicate hotkey\"), so AhkLauncher shows an error and the profile doesn't load")
            node.status = Status.WARN
        key = system.lower()
        if wheels and key in index.systems and not index.reachable(key):
            node.name += " (wheel hidden or not on the Main Menu)"
            _cap_at_info(node)
        stopped += node.status in (Status.WARN, Status.FAIL)
        parent.children.append(node)

    lost = 0
    for item in unloaded:
        names = [p.name for p in item.paths]
        count = f"{len(names)} profile{'s' if len(names) != 1 else ''}"
        folder = rl.ahk_dir / item.system
        if item.kind == "folder":
            detail = f"{count} in a folder no wheel is named after, so none of them loads"
            fix = (f"Name the folder {folder} exactly as the wheel is on the Main Menu, "
                   "or delete it if the wheel is gone")
            if item.matches:
                wheel, hits = item.matches
                detail += f"; {hits} of them are named after games on the {wheel} wheel"
                fix = f"Rename {folder} to {wheel}"
            node = Check(name=f"{item.system}\\", status=Status.WARN, detail=detail, fix=fix)
        elif item.kind == "wheel":
            near = f' (closest wheel: "{item.closest[0][1]}")' if item.closest else ""
            node = Check(name=names[0], status=Status.WARN,
                         detail=f"no wheel is named {item.system}, so it never loads{near}",
                         fix=(f"A whole wheel's profile is {rl.ahk_dir}\\<wheel>.ahk, named as the Main Menu has "
                              f"the wheel; a game's or an emulator's goes in {rl.ahk_dir}\\<wheel>\\"))
        elif item.kind == "name":
            closest = dict(item.closest)
            shown = [f'{n} (closest game: "{closest[n]}")' if n in closest else n for n in names]
            node = Check(name=item.system, status=Status.WARN,
                         detail=f"{count} named after no game or emulator on this wheel, so they never load: "
                                f"{_some(shown)}",
                         fix=(f"In {folder}, name each exactly as the game is in the {item.system} database, "
                              "or after an emulator its games launch with; delete it if the game is gone"))
        elif item.kind == "waiting":
            node = Check(name=f"{item.system} (emulators no game uses)", status=Status.INFO,
                         detail=f"{count} named after an emulator no game on this wheel launches with yet: "
                                f"{_some(names)}")
        elif item.kind == "off":
            node = Check(name=item.system, status=Status.INFO,
                         detail=f"the AHK keymapper is off for this wheel, so its {count} don't load",
                         fix=(f"Set Keymapper_AHK_Method=Internal under [Keymapper] in {rl.settings}\\"
                              f"{item.system}\\RocketLauncher.ini (or use_global, with it set in "
                              "Global RocketLauncher.ini) if they should"))
        else:
            node = Check(name=f"{item.system} (subfolders)", status=Status.INFO,
                         detail=f"{count} in subfolders, which RocketLauncher never reads: {_some(names)}",
                         fix=f"Move a profile that should load up into {folder}")
        if not item.reachable:
            node.name += " (wheel hidden or not on the Main Menu)"
            _cap_at_info(node)
        if node.status == Status.WARN:
            lost += len(names)
        parent.children.append(node)

    total = f"{len(profiles)} profile{'s' if len(profiles) != 1 else ''}"
    parts = []
    if stopped:
        parts.append(f"{stopped} with a hotkey defined twice")
    if lost:
        parts.append(f"{lost} that never load{'s' if lost == 1 else ''}")
    if unreadable:
        parts.append(f"{unreadable} that can't be read")
    if parts:
        parent.detail = f"{total}: " + "; ".join(parts)
    elif parent.children:
        parent.detail = f"{total}: only notes on profiles players can't reach or that wait on purpose"
    elif wheels:
        parent.detail = f"{total}: no hotkey defined twice, each named after a wheel, game or emulator"
    else:
        parent.detail = f"{total}: no hotkey defined twice (names not checked: no HyperSpin Main Menu)"
    parent.status = _worst(c.status for c in parent.children)
    return parent


# Future Pinball's own type library ("Future Pinball 1.0 Type Library").
# Table scripts can't start unless it's registered with Windows.
FUTURE_PINBALL_TYPELIB = "{FB22A459-4AD0-4CB3-B959-15158F7139F5}"
_FUTURE_PINBALL_EXES = ("future pinball.exe", "fploader.exe")


def _future_pinball_typelib_path() -> Optional[str]:
    """The program the type library is registered for, ``""`` if its path is blank, None if it isn't registered.

    HKEY_CLASSES_ROOT is the current user's classes merged over the machine's,
    so one look finds an all-users and a per-user registration.
    """
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT,
                            rf"TypeLib\{FUTURE_PINBALL_TYPELIB}\1.0\0\win32") as key:
            return str(winreg.QueryValueEx(key, None)[0] or "")
    except OSError:
        return None


def check_future_pinball_typelib(config: Config) -> Check:
    """Future Pinball's scripting library, missing from a copied install.

    Future Pinball needs its own type library registered with Windows for
    table scripts to run.  A folder copied from another PC or an older drive
    has no registration, and running the program as a normal user doesn't add
    one.  The table then loads, draws and changes camera, but its script never
    starts, so coin, start, flippers and the score displays do nothing.  A
    missing registration is a WARN when RocketLauncher has Future Pinball; one
    naming a program that's gone is a WARN too.  Windows only; diagnosis only.
    """
    import sys

    name = "Future Pinball scripting"
    exes: list[Path] = []
    for _section, exe, candidates in _rl_emulator_entries(config):
        if exe in _FUTURE_PINBALL_EXES:
            for candidate in candidates:
                # BAM's FPLoader.exe sits one folder below Future Pinball.exe.
                here = candidate if exe == _FUTURE_PINBALL_EXES[0] else candidate.parent.parent / "Future Pinball.exe"
                if here.is_file() and here not in exes:
                    exes.append(here)
    if not exes:
        return Check(name=name, status=Status.INFO, detail="Future Pinball isn't set up in RocketLauncher")
    if sys.platform != "win32":
        return Check(name=name, status=Status.INFO, detail="can only be checked on Windows")

    registered = _future_pinball_typelib_path()
    if registered is None:
        return Check(
            name=name, status=Status.WARN,
            detail=("its type library isn't registered, so table scripts never start: "
                    "coin, start, flippers and displays do nothing"),
            fix=("Register it for your Windows user (no administrator needed): see "
                 "\"Register Future Pinball's type library\" in docs/troubleshooting.md"))
    if registered and not Path(registered).is_file():
        return Check(
            name=name, status=Status.WARN,
            detail=f"its type library is registered for {registered}, which isn't there",
            fix="Register it again from where Future Pinball is now (docs/troubleshooting.md)")
    return Check(name=name, status=Status.OK,
                 detail="type library registered" + (f" for {registered}" if registered else ""))


# Adobe's Flash ActiveX control (Flash.ocx), the Flash player EZ Flasher hosts.
# Windows' Flash removal update (KB4577586) takes it out of Windows 10; Windows
# 11 never had it.
FLASH_ACTIVEX_CLSID = "{D27CDB6E-AE6D-11cf-96B8-444553540000}"
_EZ_FLASHER_MODULE = "ez flasher.ahk"
_FLASH_PROJECTOR_MODULE = "flash player projector.ahk"


def _flash_activex_registered() -> bool:
    """Whether Windows has the Flash ActiveX control, in the 64-bit or the
    32-bit view of ``HKEY_CLASSES_ROOT\\CLSID`` (the current user's classes
    merged over the machine's)."""
    import winreg

    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        try:
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, rf"CLSID\{FLASH_ACTIVEX_CLSID}",
                                0, winreg.KEY_READ | view):
                return True
        except OSError:
            continue
    return False


def _ini_section_as_written(ini: Path, low: str) -> str:
    """Section *low* (lower-cased, as :func:`_read_rl_ini` gives it) with the
    capitals it has in *ini*; *low* itself when it can't be read."""
    try:
        text = _read_windows_text(ini)
    except OSError:
        return low
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("[") and "]" in s and s[1:s.rindex("]")].strip().lower() == low:
            return s[1:s.rindex("]")].strip()
    return low


def check_ez_flasher(config: Config) -> Check:
    """Wheels that start games with EZ Flasher on a PC without Flash's ActiveX control.

    RocketLauncher's EZ Flasher module runs ``flasher.exe``, a small .NET
    program that has no Flash player of its own: it shows each game in Adobe's
    Flash ActiveX control.  Windows' Flash removal update takes that control
    out, and ``flasher.exe`` then quits at once, with no window and no message,
    while the module waits for its "E-Z Flasher" window until RocketLauncher
    gives up: every game goes back to the wheel after a long wait (about 43 s
    on a real cabinet).  Flash Player Projector, Adobe's standalone player
    (``flashplayer_*_sa.exe``) with RocketLauncher's module of that name,
    needs no ActiveX.

    A wheel uses EZ Flasher when its ``Default_Emulator``, or a game's
    ``Games.ini`` ``Emulator=`` (and ``System=``), names an emulator whose
    section (the wheel's own ``Emulators.ini`` first, then
    ``Global Emulators.ini``) runs the ``EZ Flasher.ahk`` module.  With the
    control missing from both registry views, that is a WARN for each wheel
    (INFO when the wheel is hidden or not on the Main Menu).  Windows only;
    diagnosis only.
    """
    import sys
    from pathlib import PureWindowsPath

    name = "EZ Flasher"
    if not config.rocketlauncher_dir or not Path(config.rocketlauncher_dir).is_dir():
        return Check(name=name, status=Status.INFO, detail="rocketlauncher_dir not configured; skipping")
    look = _RomLookup(Path(config.rocketlauncher_dir))

    def section_of(emulator: str, system: str) -> Optional[dict]:
        """The ``[<emulator>]`` keys RocketLauncher reads for *system*: its own file's, else the global one's."""
        found = look.system(system)
        data = found[2] if found else {}
        return data.get(emulator.lower(), look.global_emus.get(emulator.lower()))

    def module_name(emulator: str, section: dict) -> str:
        # Module= (a bare name, a path below Modules\<emulator>, or a full path), default <emulator>.ahk.
        return PureWindowsPath(section.get("module", "").strip().strip('"') or f"{emulator}.ahk").name.lower()

    def default_emulator(system: str) -> str:
        found = look.system(system)
        return found[2][found[1]].get("default_emulator", "").strip() if found else ""

    def runs_ez_flasher(emulator: str, system: str) -> bool:
        section = section_of(emulator, system) if emulator else None
        return section is not None and module_name(emulator, section) == _EZ_FLASHER_MODULE

    def projector_for(system: str) -> str:
        """An emulator section that runs Flash Player Projector's module, named as
        written (the wheel's own settings file first), or ""."""
        found = look.system(system)
        for ini, data in ([(found[0], found[2])] if found else []) + [(look.global_emus_ini, look.global_emus)]:
            for emu, keys in data.items():
                if module_name(emu, keys) == _FLASH_PROJECTOR_MODULE:
                    return _ini_section_as_written(ini, emu)
        return ""

    try:
        with os.scandir(look.settings_dir) as it:
            systems = sorted((e.name for e in it if e.is_dir()), key=str.lower)
    except OSError:
        systems = []
    hs = Path(config.hyperspin_dir) if config.hyperspin_dir else None
    have_db = hs is not None and hs.is_dir()

    # (system, settings file, default emulator or "", games on it, games through Games.ini, wheel's games)
    users: list[tuple[str, Path, str, int, int, int]] = []
    for system in systems:
        found = look.system(system)
        if found is None:
            continue
        default = default_emulator(system)
        on_default = runs_ez_flasher(default, system)
        overrides = look.game_overrides(system)
        # lower-cased game -> uses EZ Flasher, for games whose Games.ini picks an emulator or a system
        picked = {game: runs_ez_flasher(emu.strip() or default_emulator(other.strip()), other.strip() or system)
                  for game, (emu, other) in overrides.items() if emu.strip() or other.strip()}
        if not on_default and not any(picked.values()):
            continue
        games = _wheel_games(system, config.databases_dir)[0] if have_db else []
        if games:
            keys = [g.lower() for g in games]
            via_default = sum(1 for k in keys if k not in picked) if on_default else 0
            via_games_ini = sum(1 for k in keys if picked.get(k))
            if not via_default + via_games_ini:
                continue  # every game the wheel lists picks another emulator
        else:
            via_default = 0
            via_games_ini = sum(1 for v in picked.values() if v)
        users.append((system, found[0], default if on_default else "", via_default, via_games_ini, len(games)))
    if not users:
        return Check(name=name, status=Status.INFO, detail="no wheel starts games with RocketLauncher's EZ Flasher module")
    if sys.platform != "win32":
        return Check(name=name, status=Status.INFO, detail="can only be checked on Windows")
    wheels = (f"{len(users)} wheel{'s' if len(users) != 1 else ''} "
              f"{'use' if len(users) != 1 else 'uses'} it")
    if _flash_activex_registered():
        return Check(name=name, status=Status.OK,
                     detail=f"the Flash ActiveX control EZ Flasher needs is registered ({wheels})")

    mm_path = hs / "Databases" / "Main Menu" / "Main Menu.xml" if hs is not None else None
    on_menu = {w.lower() for w in _main_menu_wheels(mm_path)} if mm_path is not None else set()
    hidden = {w.lower() for w in _hidden_main_menu_wheels(mm_path)} if mm_path is not None else set()
    parent = Check(name=name, status=Status.OK)
    for system, ini, default, via_default, via_games_ini, total in users:
        projector = projector_for(system)
        target = projector or "Flash Player Projector"
        parts: list[str] = []
        fixes: list[str] = []
        if default and (via_default or not total):
            share = (("all " if via_default == total else f"{via_default} of ") + f"{total} games" if total > 1
                     else "its game" if total else "its games")
            parts.append(f"{share} (Default_Emulator={default})")
            fixes.append(f"set Default_Emulator={target} in {ini}")
        if via_games_ini:
            parts.append(f"{via_games_ini} game{'s' if via_games_ini != 1 else ''} (by Games.ini)")
            fixes.append(f"set their Emulator={target} in {look.settings_dir / system / 'Games.ini'}")
        node = Check(name=system, status=Status.WARN,
                     detail="EZ Flasher starts " + " and ".join(parts) + ", and can't start any of them",
                     fix=("Use Flash Player Projector: " + ", and ".join(fixes)
                          + ("" if projector else " (first add an emulator for Adobe's standalone "
                                                  "flashplayer_*_sa.exe with RocketLauncher's Flash Player "
                                                  "Projector module)")))
        if on_menu and (system.lower() not in on_menu or system.lower() in hidden):
            node.name += " (wheel hidden or not on the Main Menu)"
            _cap_at_info(node)
        parent.children.append(node)
    parent.status = _worst(c.status for c in parent.children)
    parent.detail = (f"the Flash ActiveX control isn't registered (Windows' Flash removal takes it out), "
                     f"so EZ Flasher quits at once and RocketLauncher waits for its window: {wheels}")
    parent.fix = ("Start Flash games with Flash Player Projector (Adobe's standalone player), "
                  "which needs no ActiveX: see \"Flash games wait, then go back to the wheel\" in docs/troubleshooting.md")
    return parent


# ─── DOSBox game configs ──────────────────────────────────────────────────────
#
# RocketLauncher's DOSBox module (2.0.x, made for eXoDOS sets) gives each game a
# short folder name from ``ZipMapping\<System>.ini`` and starts DOSBox with that
# game's own ``<Config_Folder>\<short>\dosbox.conf``.  A missing one stops the
# game with a CheckFile error before DOSBox starts, while every RocketLauncher
# check passes.

# Text only the eXoDOS-style DOSBox module has (it may be renamed, e.g.
# "DOSBox (Alt+Enter).ahk"); other DOSBox modules start games differently.
_DOSBOX_MODULE_MARKS = ("zipmapping", "config_folder")


class _DosboxModules:
    """The eXoDOS-style DOSBox modules and their INIs, each read once per run."""

    def __init__(self, look: _RomLookup):
        self.look = look
        self._texts: dict[str, str] = {}
        self._inis: dict[str, dict[str, dict[str, str]]] = {}

    def text(self, module: Path) -> str:
        """The module's source, lower-cased ("" when it can't be read)."""
        key = os.path.normcase(str(module))
        if key not in self._texts:
            try:
                self._texts[key] = _read_windows_text(module).lower()
            except OSError:
                self._texts[key] = ""
        return self._texts[key]

    def ini(self, path: Path) -> dict[str, dict[str, str]]:
        key = os.path.normcase(str(path))
        if key not in self._inis:
            self._inis[key] = _read_rl_ini(path)
        return self._inis[key]

    def matches(self, module: Optional[Path]) -> bool:
        """Whether *module* is the eXoDOS-style DOSBox module."""
        if module is None or not module.name.lower().startswith("dosbox") or not self.look.exists(module):
            return False
        text = self.text(module)
        return all(mark in text for mark in _DOSBOX_MODULE_MARKS)

    def setting(self, module: Path, sections: list[str], key: str) -> str:
        """A setting as the module's ``IniReadCheck(settingsFile, "Settings|<game>", …)``
        reads it from ``<module folder>\\<module name>.ini``: the last of
        *sections* with a value wins ("" when none has one)."""
        data = self.ini(module.parent / f"{module.stem}.ini")
        value = ""
        for section in sections:
            value = data.get(section.lower(), {}).get(key.lower(), "").strip() or value
        return value


def _dosbox_saves(system: str, look: _RomLookup, mods: _DosboxModules, module: Path) -> Optional[Check]:
    """INFO when RocketLauncher deletes the wheel's unpacked games, and with them
    the saves DOS games keep in their own folders; None when it keeps them.

    RL's ``7zCleanUp`` deletes the game it unpacked when ``7z_Delete_Temp`` is
    true and ``7z_Games_to_Keep`` (``Settings\\RocketLauncher.ini`` only, for
    every system) is blank; when that is a number, it keeps only that many of
    the newest folders in the unpack folder, whatever ``7z_Delete_Temp`` says.
    A module that sets ``sevenZGamesToKeep`` itself decides on its own."""
    import re

    if look.rl_setting(system, "7z", "7z_enabled", "false").lower() != "true":
        return None
    if re.search(r"(?m)^\s*sevenzgamestokeep\s*:?=", mods.text(module)):
        return None
    general = look.settings_dir / "RocketLauncher.ini"
    keep = mods.ini(general).get("7z", {}).get("7z_games_to_keep", "").strip()
    delete = look.rl_setting(system, "7z", "7z_delete_temp", "true").lower() == "true"
    own = look.settings_dir / system / "RocketLauncher.ini"
    if keep.isdigit():
        kept = int(keep)
        if kept == 0:
            what = "every unpacked game's folder is deleted"
        elif kept == 1:
            what = "only the newest unpacked game keeps its folder"
        else:
            what = f"only the {kept} newest unpacked games keep their folders"
        detail = (f"DOS games save inside their own folder, but {what}: 7z_Games_to_Keep={keep} "
                  f"under [7z] in {general} (for every system; it overrides 7z_Delete_Temp)")
        fix = (f"Set 7z_Delete_Temp=false under [7z] in {own}, and (since 7z_Games_to_Keep is for every "
               f"system) set sevenZGamesToKeep := \"\" above StartModule() in {module.name}, so it also covers "
               "RocketLauncher's own clean-up after an error")
    elif delete:
        detail = ("DOS games save inside their own folder, but RocketLauncher deletes each game's "
                  "unpacked folder when it closes (7z_Delete_Temp=true)")
        fix = f"Set 7z_Delete_Temp=false under [7z] in {own}"
    else:
        return None
    return Check(name="Saves", status=Status.INFO, detail=detail, fix=fix)


def _wheel_dosbox(system: str, look: _RomLookup, mods: _DosboxModules, databases_dir: Path) -> Optional[Check]:
    """One wheel's node for :func:`check_dosbox_game_configs`; None when none of
    its games starts through the eXoDOS-style DOSBox module."""

    def dosbox(src: Optional[_RomSource]) -> bool:
        return src is not None and not src.stops and mods.matches(look.module_file(src))

    overrides = look.game_overrides(system)
    own = look.source(system)
    if not dosbox(own) and not any(
        dosbox(look.source(other, emu) if other and other.lower() != system.lower()
               else look.source(system, emu) or own)
        for emu, other in overrides.values()
    ):
        return None

    games, raw = _wheel_games(system, databases_dir)
    missing: list[tuple[str, Path, Path]] = []  # (game, expected config, ZipMapping INI)
    no_folder: list[tuple[str, str]] = []       # (game, short name): extracted sets only
    saves: dict[str, Check] = {}
    checked = unfound = unknown = 0
    for name in games:
        src, _other = look.game_source(system, name, overrides)
        if src is None or src.stops:
            continue  # RL stops before any module runs (the ROM paths check)
        rl_name = raw.get(name, name)  # RL gets the XML name exactly as written
        module = look.module_file(src, rl_name)
        if not mods.matches(module):
            continue
        picked = look.pick(src, rl_name) if src.checkable() else None
        rom_name = picked.rom_name if picked is not None else rl_name
        mapping_ini = module.parent / "ZipMapping" / f"{src.system}.ini"
        short = mods.ini(mapping_ini).get("mapping", {}).get(rom_name.lower(), "").strip() or rom_name
        folder_setting = mods.setting(module, ["Settings"], "Config_Folder").strip('"').strip()
        if look.rl_setting(src.system, "7z", "7z_enabled", "false").lower() != "true":
            # Unpacked sets: the module looks for a <short> folder in each Rom_Path
            # folder, the last one found wins, and stops when there is none.
            found = [f for _el, f in src.folders if f is not None and look.exists(f / short)]
            if not found:
                if src.checkable():
                    no_folder.append((name, short))
                else:
                    unknown += 1
                continue
            rom_dir: Optional[Path] = found[-1]
        elif picked is not None:
            rom_dir = picked.rom_dir
        elif src.checkable():
            # "Cannot find Rom"; under Skipchecks RL carries on and the module
            # stops instead ("Couldn't find <game>").  The ROM paths check's job.
            unfound += 1
            continue
        else:
            rom_dir = None  # a drive path off Windows
        if folder_setting:
            config_dir = _resolve_rom_path(folder_setting, look.rl_dir)
        elif rom_dir is not None:
            config_dir = rom_dir / ("!win3x" if "windows" in src.system.lower() else "!dos")
        else:
            config_dir = None
        if config_dir is None:
            unknown += 1
            continue
        conf_name = mods.setting(module, ["Settings", rom_name], "Conf_File") or "dosbox.conf"
        checked += 1
        # The config folder is listed once; the game's own folder only when it's there.
        configs = look.listing(config_dir)
        sub = configs[1].get(short.lower()) if configs is not None else None
        if sub is None or not look.exists(config_dir / sub / conf_name):
            missing.append((name, config_dir / short / conf_name, mapping_ini))
        if src.system.lower() not in saves:
            note = _dosbox_saves(src.system, look, mods, module)
            if note is not None:
                saves[src.system.lower()] = note

    node = Check(name=system, status=Status.OK)
    if missing:
        rows = [f"{g}: {conf}" for g, conf, _m in missing]
        node.children.append(Check(
            name="Configs", status=Status.WARN,
            detail=(f"{len(missing)}/{checked} games won't start: the DOSBox module stops with a CheckFile "
                    f"error when the game's config isn't there: {_some(rows, 3)}"),
            fix=(f"Give each game its config at that path, or map the game to the config folder it has: "
                 f"<game>=<folder> under [mapping] in {missing[0][2]}"),
        ))
    if no_folder:
        rows = [g if s == g else f"{g} [{s}]" for g, s in no_folder]
        node.children.append(Check(
            name="Game folders", status=Status.WARN,
            detail=(f"{len(no_folder)} games won't start: no Rom_Path folder holds their folder, so the "
                    f"module stops (\"Couldn't find a folder …\"): {_some(rows, 5)}"),
            fix="Unpack each game into a folder named after it (or its ZipMapping name) in Rom_Path",
        ))
    node.children.extend(saves.values())

    notes = []
    if checked and not missing:
        notes.append(f"{checked} games OK")
    if unfound:
        notes.append(f"{unfound} not found by RocketLauncher (see ROM paths)")
    if unknown:
        notes.append(f"{unknown} with paths that can't be checked on this OS")
    node.detail = "; ".join(notes)
    node.status = _worst([c.status for c in node.children])
    return node


def check_dosbox_game_configs(config: Config) -> Check:
    """Does each game RocketLauncher starts with the eXoDOS-style DOSBox module
    have its own DOSBox config?

    That module (``Modules\\DOSBox\\DOSBox.ahk`` 2.0.x and renamed copies such
    as ``DOSBox (Alt+Enter).ahk``) maps the game to a short folder name under
    ``[mapping]`` in ``ZipMapping\\<System>.ini`` beside it (else the game's
    name) and starts DOSBox with ``<Config_Folder>\\<short>\\<Conf_File>``:
    ``Config_Folder`` under ``[Settings]`` in the module's INI (relative to the
    RocketLauncher folder), else ``!dos`` (``!win3x`` for a Windows system) in
    the folder RocketLauncher found the game in; ``Conf_File`` under the
    game's own section or ``[Settings]``, else ``dosbox.conf``.  A missing
    config stops the game before DOSBox starts: WARN, listing the games.  For
    unpacked sets (7z off) a game whose folder isn't in Rom_Path is a WARN too.

    DOS games keep their saves in their own folder, which RocketLauncher may
    delete after each game (``7z_Delete_Temp``, and ``7z_Games_to_Keep`` in
    ``Settings\\RocketLauncher.ini``, which applies to every system): INFO,
    unless the module sets ``sevenZGamesToKeep`` itself.  Wheels switched off
    on the Main Menu are capped at INFO.  Diagnosis only.
    """
    name = "DOSBox game configs"
    if not config.hyperspin_dir or not Path(config.hyperspin_dir).is_dir():
        return Check(name=name, status=Status.INFO, detail="hyperspin_dir not configured; skipping")
    if not config.rocketlauncher_dir:
        return Check(name=name, status=Status.INFO, detail="rocketlauncher_dir not configured; skipping")

    from .rocketlauncher import SKIP_GENERATE_CONFIG

    mm_path = Path(config.hyperspin_dir) / "Databases" / "Main Menu" / "Main Menu.xml"
    look = _RomLookup(Path(config.rocketlauncher_dir))
    mods = _DosboxModules(look)
    hidden = _hidden_main_menu_wheels(mm_path)
    parent = Check(name=name, status=Status.OK)
    for system in _main_menu_wheels(mm_path):
        if system in SKIP_GENERATE_CONFIG:
            continue
        node = _wheel_dosbox(system, look, mods, config.databases_dir)
        if node is None:
            continue
        if system in hidden:
            node.name = f"{system} (hidden on the Main Menu)"
            _cap_at_info(node)
        parent.children.append(node)
    if not parent.children:
        return Check(name=name, status=Status.INFO, detail="no wheels start games with the eXoDOS DOSBox module")
    parent.status = _worst(c.status for c in parent.children)
    return parent


# ─── bezels around an emulator window RocketLauncher doesn't resize ─────────
#
# With a bezel image, RocketLauncher's BezelStart() sets Fullscreen := false, so
# the emulator runs in a window.  A module that calls BezelStart("fixResMode")
# (for emulators that can't take a window size from outside) gets no resize:
# RocketLauncher centers the window at the size the emulator gave it and scales
# the bezel image down until its screen area fits around that window.  So the
# game is only as big as the emulator's own window.

# File types RocketLauncher's bezel code looks for (Bezel_Supported_Image_Files).
_BEZEL_IMAGE_EXTS = (".png", ".gif", ".tif", ".bmp", ".jpg")

# ZiNc's OpenGL renderer has no resolution setting: it draws 640x480 only.
_FIXED_SIZE_EMULATORS = {"zinc": "ZiNc's renderer draws only 640x480"}


def _module_bezel_mode(module: Path, cache: dict) -> str:
    """How RocketLauncher *module* starts its bezel: ``"fixed"`` when every
    ``BezelStart(...)`` call outside a comment passes ``fixResMode``, ``"some"``
    when only some do (the module picks one by a setting), ``"normal"`` when
    none do, and ``""`` when it has no call or can't be read."""
    import re

    if module in cache:
        return cache[module]
    try:
        text = module.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    calls: list[str] = []
    in_block = False
    for line in text.splitlines():
        s = line.strip()
        if in_block:
            in_block = not s.startswith("*/")
            continue
        if s.startswith("/*"):
            in_block = "*/" not in s
            continue
        # AutoHotkey: ";" starts a comment at the start of a line or after a space or tab.
        code = re.split(r"(?:^|[ \t]);", line, maxsplit=1)[0]
        calls.extend(m.group(1) for m in re.finditer(r"\bBezelStart\s*\(([^)]*)\)", code, re.I))
    fixed = sum("fixresmode" in c.lower() for c in calls)
    mode = "" if not calls else "fixed" if fixed == len(calls) else "some" if fixed else "normal"
    cache[module] = mode
    return mode


def _bezel_images(folder: Path) -> list[str]:
    """Names of the bezel images (``Bezel*.<image>``) directly in *folder*, sorted."""
    try:
        with os.scandir(folder) as it:
            return sorted(e.name for e in it if e.is_file()
                          and e.name.lower().startswith("bezel")
                          and e.name.lower().endswith(_BEZEL_IMAGE_EXTS))
    except OSError:
        return []


def _bezel_screen_size(media: Path, wheel: str, emulator: str) -> Optional[tuple[int, int, Path]]:
    """``(width, height, INI)`` of the screen area of the bezel RocketLauncher
    shows on *wheel*'s games with no bezel of their own: the first folder of
    RL's search order (the wheel's ``_Default``, then the global one) that has
    a bezel image, read from the ``.ini`` beside its first image.  None when
    there's no such image, or its INI has no screen corners."""
    bezels = media / "Bezels"
    for folder in (bezels / wheel / "_Default" / emulator / "Horizontal", bezels / wheel / "_Default" / emulator,
                   bezels / wheel / "_Default" / "Horizontal", bezels / wheel / "_Default",
                   bezels / "_Default" / "Horizontal", bezels / "_Default"):
        images = _bezel_images(folder)
        if not images:
            continue
        ini = folder / f"{Path(images[0]).stem}.ini"
        general = _read_rl_ini(ini).get("general", {})
        try:
            x1, y1, x2, y2 = (int(float(general[f"bezel screen {corner} {axis} coordinate"]))
                              for corner, axis in (("top left", "x"), ("top left", "y"),
                                                   ("bottom right", "x"), ("bottom right", "y")))
        except (KeyError, ValueError):
            return None
        return (x2 - x1, y2 - y1, ini) if x2 > x1 and y2 > y1 else None
    return None


def _wheel_has_bezel_art(media: Path, wheel: str) -> tuple[bool, set[str]]:
    """``(any game gets a bezel, {lower-cased game: own bezel folder})`` for
    *wheel*: a bezel image anywhere under the wheel's ``_Default`` or the
    global ``Bezels\\_Default`` reaches every game; ``Bezels\\<wheel>\\<game>``
    reaches that game only."""
    bezels = media / "Bezels"
    shared = False
    for root in (bezels / wheel / "_Default", bezels / "_Default"):
        if root.is_dir():
            for folder, _dirs, _files in os.walk(root):
                if _bezel_images(Path(folder)):
                    shared = True
                    break
        if shared:
            break
    own: set[str] = set()
    try:
        with os.scandir(bezels / wheel) as it:
            own = {e.name.lower() for e in it
                   if e.is_dir() and e.name.lower() != "_default" and _bezel_images(Path(e.path))}
    except OSError:
        pass
    return shared, own


def check_bezel_window(config: Config) -> Check:
    """Games RocketLauncher shows inside a bezel, but at the emulator's own window size.

    With a bezel image, RocketLauncher's ``BezelStart()`` turns the module's
    ``Fullscreen`` off, so the emulator runs in a window.  A module that calls
    ``BezelStart("fixResMode")`` gets no resize: RocketLauncher centers the
    window at the size the emulator gave it and shrinks the bezel image until
    its screen area fits around it.  Bezels are on for a game when
    ``Bezel_Enabled`` under ``[Bezel]`` in ``Settings\\<System>\\RocketLauncher.ini``
    (``use_global``: ``Global RocketLauncher.ini``) or the game's own section
    in ``Game Options.ini`` says ``true``, and a bezel image reaches it.

    A game started with ZiNc, whose renderer draws only 640x480, is a WARN:
    it plays in a small window in the middle of the screen.  Other modules
    that always use ``fixResMode`` are INFO, with the bezel's screen area the
    emulator's window should match.  Each game's emulator comes from its
    ``Games.ini`` ``Emulator=`` / ``System=``, else the wheel's
    ``Default_Emulator``; modules that pick the mode by a setting are not
    judged.  Wheels switched off on the Main Menu are skipped.  Diagnosis only.
    """
    from pathlib import PureWindowsPath

    from .rocketlauncher import SKIP_GENERATE_CONFIG

    name = "Bezel window size"
    if not config.hyperspin_dir or not Path(config.hyperspin_dir).is_dir():
        return Check(name=name, status=Status.INFO, detail="hyperspin_dir not configured; skipping")
    if not config.rocketlauncher_dir:
        return Check(name=name, status=Status.INFO, detail="rocketlauncher_dir not configured; skipping")

    mm_path = Path(config.hyperspin_dir) / "Databases" / "Main Menu" / "Main Menu.xml"
    hidden = {w.lower() for w in _hidden_main_menu_wheels(mm_path)}
    look = _RomLookup(Path(config.rocketlauncher_dir))
    modules = look.modules_dir()
    raw_media = _read_rl_ini(look.settings_dir / "RocketLauncher.ini").get("settings", {}).get(
        "rocketlauncher_media_path", "").strip().strip('"')
    media = (_resolve_rom_path(raw_media, look.rl_dir) if raw_media else None) or look.rl_dir / "Media"
    modes: dict = {}
    defaults: dict[str, str] = {}

    def default_emulator(system: str) -> str:
        if system not in defaults:
            found = look.system(system)
            defaults[system] = found[2][found[1]].get("default_emulator", "").strip() if found else ""
        return defaults[system]

    def module_for(emulator: str, system: str) -> Optional[tuple[Path, str, str]]:
        """``(module file, its mode, emulator program name)`` RL uses for *emulator* on *system*."""
        if not emulator:
            return None
        found = look.system(system)
        data = found[2] if found else {}
        # Like RL, the system's own [<emulator>] section when it has one, else the global one.
        section = data.get(emulator.lower(), look.global_emus.get(emulator.lower()))
        if section is None:
            return None
        # RocketLauncher resolves Module= from Modules\<emulator>\ (default <emulator>.ahk).
        module = PureWindowsPath(section.get("module", "").strip().strip('"') or f"{emulator}.ahk")
        if module.drive:
            if os.name != "nt":
                return None
            path = Path(str(module))
        else:
            path = _windows_case(Path(os.path.normpath(modules.joinpath(emulator, *module.parts))))
        program = PureWindowsPath(next((section[k] for k in _EMU_PATH_KEYS if section.get(k)), "")).name
        return path, _module_bezel_mode(path, modes), program

    parent = Check(name=name, status=Status.OK)
    with_bezels = 0
    for wheel in _main_menu_wheels(mm_path):
        if wheel in SKIP_GENERATE_CONFIG or wheel.lower() in hidden:
            continue
        rl_ini = look.settings_dir / wheel / "RocketLauncher.ini"
        options_ini = look.settings_dir / wheel / "Game Options.ini"
        wheel_on = look.rl_setting(wheel, "bezel", "bezel_enabled", "false").strip().lower() == "true"
        per_game = {game: keys["bezel_enabled"].strip().lower()
                    for game, keys in _read_rl_ini(options_ini).items()
                    if keys.get("bezel_enabled", "").strip().lower() in ("true", "false")}
        if not wheel_on and "true" not in per_game.values():
            continue
        shared, own = _wheel_has_bezel_art(media, wheel)
        if not shared and not own:
            continue
        with_bezels += 1
        overrides = look.game_overrides(wheel)
        launches = {(emu or default_emulator(other or wheel), other or wheel) for emu, other in overrides.values()}
        launches.add((default_emulator(wheel), wheel))
        if not any((module_for(e, s) or ("", "", ""))[1] == "fixed" for e, s in launches):
            continue  # no emulator this wheel starts draws its bezel in fixResMode
        games, _ = _wheel_games(wheel, config.databases_dir)
        groups: dict[tuple[str, Path], dict] = {}
        for game in games:
            key = game.lower()
            if per_game.get(key, "true" if wheel_on else "false") != "true" or not (shared or key in own):
                continue
            emu, other = overrides.get(key, ("", ""))
            system = other or wheel
            emulator = emu or default_emulator(system)
            found = module_for(emulator, system)
            if found is None or found[1] != "fixed":
                continue
            g = groups.setdefault((emulator, found[0]), {"program": found[2], "games": 0})
            g["games"] += 1
        for (emulator, module), g in sorted(groups.items(), key=lambda kv: kv[0][0].lower()):
            count = (f"all {g['games']} games" if g["games"] == len(games) and g["games"] > 1
                     else f"{g['games']} of {len(games)} games" if len(games) > 1 else "its game")
            # With the wheel's bezels off, these games have them on through Game Options.ini.
            where = "" if wheel_on else f" (Bezel_Enabled=true in their sections of {options_ini})"
            start = "start" if g["games"] > 1 else "starts"
            off = (f"set Bezel_Enabled=false under [Bezel] in {rl_ini}" if wheel_on
                   else f"take Bezel_Enabled=true out of those games' sections in {options_ini}")
            program = g["program"].lower()
            fixed_size = next((why for exe, why in _FIXED_SIZE_EMULATORS.items()
                               if program.startswith(exe) or module.name.lower() == f"{exe}.ahk"), "")
            if fixed_size:
                parent.children.append(Check(
                    name=f"{wheel} ({emulator})", status=Status.WARN,
                    detail=(f"bezels are on for {count}{where}, which {start} with {emulator}, and {fixed_size}: "
                            f"with a bezel RocketLauncher keeps it in a window ({module.name} uses fixResMode), "
                            "centers that window at its own size and shrinks the bezel around it, so the game "
                            "plays in a small window in the middle of the screen"),
                    fix=(f"To fill the screen, {off}: the ZiNc module then sets FullScreen = 1 in ZiNc's "
                         "renderer.cfg itself. To keep the bezel, start these games with MAME, which RocketLauncher "
                         "sizes to the bezel's screen area"),
                ))
                continue
            size = _bezel_screen_size(media, wheel, emulator) if shared else None
            target = (f"the bezel's screen area, {size[0]}x{size[1]} ({size[2]})" if size
                      else "the bezel's screen area")
            parent.children.append(Check(
                name=f"{wheel} ({emulator})", status=Status.INFO,
                detail=(f"bezels are on for {count}{where}, which {start} with {emulator}: {module.name} uses "
                        "fixResMode, so RocketLauncher doesn't resize the emulator's window; it centers it at "
                        "its own size and shrinks the bezel to fit around it. The game is as big as "
                        f"{emulator}'s own window"),
                fix=f"Set {emulator}'s own window size to {target}, or {off}",
            ))

    if not parent.children:
        parent.detail = ("no wheel on the Main Menu shows a bezel" if not with_bezels else
                         f"{with_bezels} wheel{'s show' if with_bezels != 1 else ' shows'} bezels; none around "
                         "an emulator window RocketLauncher doesn't resize")
        return parent
    small = [c.name for c in parent.children if c.status == Status.WARN]
    sized = [c.name for c in parent.children if c.status != Status.WARN]
    parts = []
    if small:
        parts.append(f"{len(small)} wheel{'s play' if len(small) != 1 else ' plays'} in a small window inside "
                     f"{'their bezels' if len(small) != 1 else 'its bezel'} ({', '.join(small)})")
    if sized:
        parts.append(f"{len(sized)} wheel{'s show' if len(sized) != 1 else ' shows'} the game at the emulator's "
                     f"own window size inside the bezel ({', '.join(sized)})")
    parent.detail = "; ".join(parts)
    parent.status = _worst(c.status for c in parent.children)
    return parent


# ─── big games RocketLauncher unpacks at each start ─────────────────────────
#
# With 7z_Enabled=true RocketLauncher tries the 7z_Extensions (zip, rar, 7z, …)
# in front of a wheel's Rom_Extension, and a module that calls 7z() has it
# unpack the archive it finds into 7z_Extract_Path before the emulator starts.
# 7zCleanUp() deletes that folder when the game closes (7z_Delete_Temp=true),
# or all but the newest 7z_Games_to_Keep folders, so the next start unpacks it
# again.  A cartridge takes no time, but a disc image waits: on a real cabinet
# a 2.5 GB PlayStation 2 zip took 53 s to reach the emulator, and 2 s once the
# game's .iso sat beside it.

# Roughly what RocketLauncher's 7-Zip writes per second when it unpacks a disc
# image to a hard disk (3 GB in 50 s on a real cabinet), for the waits shown.
_UNPACK_BYTES_PER_S = 60 * 1000 ** 2
# Games whose files come to this much or more are listed (a wait of 4 s or more),
_UNPACK_LIST_BYTES = 256 * 1024 ** 2
# and a game of this size (a wait of about 18 s) makes it a WARN.
_UNPACK_WARN_BYTES = 1024 ** 3
# Smaller archives aren't opened to read what's inside.
_UNPACK_PEEK_BYTES = 32 * 1024 ** 2

# Cue sheets chdman's createcd reads (it can't read CloneCD's .ccd).
_UNPACK_CHD_SHEETS = ("cue", "gdi", "toc")
# A program among the files makes the archive a game folder (a PC or Xbox game,
# a MUGEN or OpenBOR build), which only works unpacked as a whole.
_UNPACK_PROGRAMS = ("exe", "xbe", "bat", "com")

# Emulators by a word their RocketLauncher name, module or program starts with:
# (words, name, reads .chd: True, False or None when it depends, note for the fix).
_UNPACK_EMULATORS = (
    (("pcsx2",), "PCSX2", True, "PCSX2 1.7 and later read .chd, and every version reads .iso"),
    (("duckstation", "swanstation"), "DuckStation", True, ""),
    (("flycast", "redream", "reicast"), "Flycast", True, ""),
    (("mame", "mess", "hbmame"), "MAME", True, ""),
    (("retroarch",), "RetroArch", None,
     "most RetroArch disc cores read .chd, among them Beetle PSX, PCE and Saturn, Genesis Plus GX, PicoDrive "
     "and Flycast; check the wheel's core, and that the module passes .chd on to it"),
    (("ssf",), "SSF", False, "SSF mounts discs through a virtual drive and can't read .chd"),
    (("mednafen",), "Mednafen", False, "Mednafen can't read .chd"),
)
# Emulators that start a game's whole unpacked folder: those games stay unpacked.
_UNPACK_KEEP_EMULATORS = ("dosbox", "mugen", "openbor", "cxbx", "dxbx", "pclauncher")


def _ahk_code(text: str) -> str:
    """*text* of an AutoHotkey script without its comments, lower-cased: ``;``
    at the start of a line or after a space or tab, and ``/* … */`` blocks."""
    import re

    lines: list[str] = []
    in_block = False
    for line in text.splitlines():
        s = line.strip()
        if in_block:
            in_block = not s.startswith("*/")
            continue
        if s.startswith("/*"):
            in_block = "*/" not in s
            continue
        lines.append(re.split(r"(?:^|[ \t]);", line, maxsplit=1)[0])
    return "\n".join(lines).lower()


def _archive_files(path: Path) -> Optional[list[tuple[str, int]]]:
    """``[(file name, unpacked bytes)]`` from the index of the archive *path*, or
    None when it can't be read here (not a zip, 7z or rar; ``py7zr`` / ``rarfile``
    not installed; a damaged archive).  Nothing is unpacked."""
    import zipfile

    suffix = path.suffix.lower()
    try:
        if suffix == ".zip":
            with zipfile.ZipFile(path) as zf:
                return [(i.filename, i.file_size) for i in zf.infolist() if not i.is_dir()]
        if suffix == ".7z":
            import py7zr  # optional dep: spindoctor[archives]

            with py7zr.SevenZipFile(path, mode="r") as sz:
                return [(i.filename, int(i.uncompressed or 0)) for i in sz.list() if not i.is_directory]
        if suffix == ".rar":
            import rarfile  # optional dep: spindoctor[archives]

            with rarfile.RarFile(path) as rf:
                return [(i.filename, i.file_size) for i in rf.infolist() if not i.isdir()]
    except Exception:  # noqa: BLE001 — an unreadable archive is judged by its own size
        return None
    return None


def _unpack_kind(files: list[tuple[str, int]]) -> tuple[str, str]:
    """``(kind, extension)`` of a game from the files in its archive: ``"program"``
    (a game folder), ``"cd"`` with its sheet (``cue`` / ``gdi`` / ``toc``),
    ``"ccd"``, ``"image"`` with the extension of the one file that holds nearly
    all of it (``iso``, ``cdi``, ``nds``…), else ``("", "")``."""
    exts = []
    for name, _size in files:
        base = name.replace("\\", "/").rsplit("/", 1)[-1]
        exts.append(base.rsplit(".", 1)[1].lower() if "." in base.strip(".") else "")
    if any(e in _UNPACK_PROGRAMS for e in exts):
        return "program", ""
    sheet = next((s for s in _UNPACK_CHD_SHEETS if s in exts), "")
    if sheet:
        return "cd", sheet
    if "ccd" in exts:
        return "ccd", "ccd"
    total = sum(size for _name, size in files)
    biggest = max(range(len(files)), key=lambda i: files[i][1], default=None)
    if biggest is not None and exts[biggest] and files[biggest][1] >= 0.9 * total:
        return "image", exts[biggest]
    return "", ""


@dataclass
class _UnpackGame:
    """A big game RocketLauncher unpacks at its start."""
    name: str           # as the wheel lists it
    rom_name: str       # RL's romName: the folder it unpacks into
    archive: Path
    size: int           # unpacked bytes, or the archive's own when *exact* is False
    exact: bool
    kind: str           # _unpack_kind
    ext: str
    twin: str           # extension of an unpacked copy beside it that RL never reaches


@dataclass
class _UnpackGroup:
    """One wheel's games RL starts through one emulator's settings."""
    src: _RomSource
    module: Optional[Path]
    code: str
    games: list[_UnpackGame] = field(default_factory=list)
    keep: bool = False  # its emulator starts whole game folders (_UNPACK_KEEP_EMULATORS)
    names: set[str] = field(default_factory=set)  # lower-cased romName of every game it unpacks, big or small


class _UnpackLook:
    """Module code, folder sizes and archive indexes, each read once per run."""

    def __init__(self, look: _RomLookup):
        self.look = look
        self._code: dict[str, str] = {}
        self._sizes: dict[str, dict[str, int]] = {}
        self._files: dict[str, Optional[list[tuple[str, int]]]] = {}
        self._game_modules: Optional[set[str]] = None
        self._modules: dict[tuple[str, str], Optional[Path]] = {}
        self._enabled: dict[str, bool] = {}
        self._calls: dict[str, bool] = {}
        self._archives: dict[str, list[str]] = {}

    def code(self, module: Optional[Path]) -> str:
        """The module's code (:func:`_ahk_code`); "" when it can't be read."""
        if module is None:
            return ""
        key = os.path.normcase(str(module))
        if key not in self._code:
            try:
                self._code[key] = _ahk_code(_read_windows_text(module))
            except OSError:
                self._code[key] = ""
        return self._code[key]

    def sizes(self, folder: Path) -> dict[str, int]:
        """``{lower-cased file name: bytes}`` of *folder*, from one listing."""
        key = os.path.normcase(str(folder))
        if key not in self._sizes:
            found: dict[str, int] = {}
            try:
                with os.scandir(folder) as it:
                    for entry in it:
                        try:
                            if entry.is_file():
                                found[entry.name.lower()] = entry.stat().st_size
                        except OSError:
                            continue
            except OSError:
                pass
            self._sizes[key] = found
        return self._sizes[key]

    def files(self, archive: Path) -> Optional[list[tuple[str, int]]]:
        """:func:`_archive_files`, once per archive (wheels share ROM folders)."""
        key = os.path.normcase(str(archive))
        if key not in self._files:
            self._files[key] = _archive_files(archive)
        return self._files[key]

    def game_modules(self) -> set[str]:
        """Lower-cased names of the games with a module of their own (``Modules\\Game Modules\\<game>``)."""
        if self._game_modules is None:
            games = self.look.listing(self.look.modules_dir() / "Game Modules")
            self._game_modules = set(games[1]) if games is not None else set()
        return self._game_modules

    def module(self, src: _RomSource, game: str) -> Optional[Path]:
        """``_RomLookup.module_file``, worked out once per emulator unless *game*
        has a game module of its own."""
        rl = self.look
        if game and game.lower() in self.game_modules():
            return rl.module_file(src, game)
        key = (src.system.lower(), src.emulator.lower())
        if key not in self._modules:
            self._modules[key] = rl.module_file(src)
        return self._modules[key]

    def unpacks(self, src: _RomSource, module: Optional[Path]) -> bool:
        """Whether RocketLauncher unpacks archives for *src*'s games: 7z is on for
        its system and *module* calls ``7z()`` (else the archive goes to the
        emulator as it is)."""
        import re

        system = src.system.lower()
        if system not in self._enabled:
            self._enabled[system] = self.look.rl_setting(src.system, "7z", "7z_enabled", "false").lower() == "true"
        if not self._enabled[system] or module is None:
            return False
        key = os.path.normcase(str(module))
        if key not in self._calls:
            self._calls[key] = bool(re.search(r"(?<![\w.])7z\s*\(", self.code(module)))
        return self._calls[key]

    def archive_exts(self, system: str) -> list[str]:
        """The extensions RocketLauncher's 7z treats as archives for *system*."""
        from .rl_rom_paths import _RL_7Z_DEFAULT_EXTENSIONS, _split_rom_extensions

        key = system.lower()
        if key not in self._archives:
            self._archives[key] = _split_rom_extensions(
                self.look.rl_setting(system, "7z", "7z_extensions", _RL_7Z_DEFAULT_EXTENSIONS))
        return self._archives[key]

    def games_to_keep(self) -> str:
        """``7z_Games_to_Keep`` (``Settings\\RocketLauncher.ini`` only, for every system)."""
        return self.look._rl_ini(self.look.settings_dir / "RocketLauncher.ini").get(
            "7z", {}).get("7z_games_to_keep", "").strip()

    def extract_dir(self, system: str) -> Optional[Path]:
        """The folder RocketLauncher unpacks *system*'s games into (``7z_Extract_Path``,
        plus ``\\<System>`` with ``7z_Attach_System_Name=true``); None when unset."""
        raw = self.look.rl_setting(system, "7z", "7z_extract_path", "").strip().strip('"')
        folder = _resolve_rom_path(raw, self.look.rl_dir) if raw else None
        if folder is not None and self.look.rl_setting(
                system, "7z", "7z_attach_system_name", "false").lower() == "true":
            folder = folder / system
        return folder

    def cleanup_folders(self, system: str) -> tuple[Optional[Path], int]:
        """``(folder, how many)``: the unpacked folders ``7zCleanUp()`` sorts by
        age for *system* when ``sevenZGamesToKeep`` is a number, deleting all
        but that many of the newest (``Lib\\7z.ahk``).  They are the subfolders
        of ``7z_Extract_Path``; with ``7z_Attach_System_Name=true``, those of its
        ``<System>`` folder (``7z_Delete_per_System=true`` in
        ``Settings\\RocketLauncher.ini``) or of every system folder in it."""
        rl = self.look
        raw = rl.rl_setting(system, "7z", "7z_extract_path", "").strip().strip('"')
        root = _resolve_rom_path(raw, rl.rl_dir) if raw else None
        if root is None:
            return None, 0

        def subfolders(folder: Path) -> list[str]:
            listed = rl.listing(folder)
            return list(listed[1].values()) if listed is not None else []

        if rl.rl_setting(system, "7z", "7z_attach_system_name", "false").lower() != "true":
            return root, len(subfolders(root))
        per_system = rl._rl_ini(rl.settings_dir / "RocketLauncher.ini").get("7z", {}).get(
            "7z_delete_per_system", "false")
        if per_system.strip().lower() == "true":
            return root / system, len(subfolders(root / system))
        return root, sum(len(subfolders(root / sub)) for sub in subfolders(root))


def _unpack_again(state: _UnpackLook, system: str, code: str) -> tuple[str, int]:
    """``(why, how many stay)``: why RocketLauncher unpacks *system*'s games again
    at the next start, through the module whose code is *code*, and how many
    unpacked games its clean-up keeps; ``("", 0)`` when they stay unpacked
    after the first start (the module never calls ``7zCleanUp()``, or neither
    ``7z_Delete_Temp`` nor ``7z_Games_to_Keep`` deletes them)."""
    import re

    if not re.search(r"(?<![\w.])7zcleanup\s*\(", code):
        return "", 0
    own = re.search(r"(?m)^\s*sevenzgamestokeep\s*:?=\s*(.*?)\s*$", code)
    if own:
        keep, where = own.group(1).strip('"').strip(), "the module's sevenZGamesToKeep"
    else:
        keep, where = state.games_to_keep(), "7z_Games_to_Keep"
    if keep.isdigit():
        n = int(keep)
        if not n:
            return f"{where}=0 deletes every unpacked game", 0
        newest = "newest unpacked game" if n == 1 else f"{n} newest unpacked games"
        return f"{where}={n} keeps only the {newest}", n
    if state.look.rl_setting(system, "7z", "7z_delete_temp", "true").lower() == "true":
        return "7z_Delete_Temp=true deletes each one when the game closes", 0
    return "", 0


def _unpack_emulator(group: _UnpackGroup) -> tuple[bool, str, Optional[bool], str]:
    """``(keep unpacked, name, reads .chd, note)`` for the emulator *group*'s
    games start with, matched by the words of its RocketLauncher name, its
    module's name and its program's name."""
    import re
    from pathlib import PureWindowsPath

    src = group.src
    names = [src.emulator, group.module.stem if group.module is not None else "",
             PureWindowsPath(src.emu_path).stem if src.emu_path else ""]
    words = [w for n in names for w in re.findall(r"[a-z0-9]+", n.lower())]

    def named(starts) -> bool:
        return any(w.startswith(s) for w in words for s in starts)

    keep = named(_UNPACK_KEEP_EMULATORS)
    for starts, name, chd, note in _UNPACK_EMULATORS:
        if named(starts):
            return keep, name, chd, note
    return keep, src.emulator or "the emulator", None, ""


def _unpack_keep_fix(group: _UnpackGroup, look: _UnpackLook, games: int) -> str:
    """How to keep *group*'s games (*games* of them) unpacked after their first start."""
    import re

    src, rl = group.src, look.look
    own = rl.settings_dir / src.system / "RocketLauncher.ini"
    steps = []
    if rl.rl_setting(src.system, "7z", "7z_delete_temp", "true").lower() == "true":
        steps.append("set 7z_Delete_Temp=false")
    own_path = rl._rl_ini(own).get("7z", {}).get("7z_extract_path", "").strip()
    if not own_path or own_path.lower() == "use_global":
        steps.append("point 7z_Extract_Path at a folder of the wheel's own, on a drive with room for all of them")
    keep = look.games_to_keep()
    module = group.module.name if group.module is not None else "the module"
    if keep.isdigit() and not re.search(r"(?m)^\s*sevenzgamestokeep\s*:?=", group.code):
        steps.append(f"set sevenZGamesToKeep := \"\" above StartModule() in {module}, as "
                     f"7z_Games_to_Keep={keep} in {rl.settings_dir / 'RocketLauncher.ini'} deletes all but "
                     "the newest, also when RocketLauncher cleans up after an error")
    if _kept_name_lost(rl, src, group.code):
        steps.append(f"start a kept game straight from its folder in {module} ({_KEPT_START_ITSELF}), as with "
                     "Skipchecks=Rom Extension 7z() loses romName when it reuses a folder")
    text = f"Keep {'them' if games != 1 else 'it'} unpacked"
    if steps:
        where = f"under [7z] in {own}, " if steps[0].startswith(("set 7z_", "point")) else ""
        text += f": {where}{'; '.join(steps)}"
    return (text + ". RocketLauncher then unpacks each game once and starts it from there while the folder's "
            "size matches the archive's (7z()'s seventh argument, AllowLargerFolders, lets the folder grow)")


def _unpack_fix(group: _UnpackGroup, look: _UnpackLook, games: list[_UnpackGame]) -> str:
    """The fix for *games*, by what's in their archives and what their emulator reads."""
    keep, name, chd, note = _unpack_emulator(group)
    if keep:
        return _unpack_keep_fix(group, look, len(games))
    src = group.src

    def the(items: list[_UnpackGame], what: str) -> str:
        """``the CD game`` / ``the 3 CD games``."""
        return f"the {what}" if len(items) == 1 else f"the {len(items)} {what}s"

    def theirs(items: list[_UnpackGame], what: str) -> str:
        """``the CD game's`` / ``the 3 CD games'``."""
        return the(items, what) + ("'s" if len(items) == 1 else "'")

    def beside(items: list[_UnpackGame]) -> str:
        return "beside its archive" if len(items) == 1 else "beside each archive"

    cd = [g for g in games if g.kind == "cd"]
    ccd = [g for g in games if g.kind == "ccd"]
    images = [g for g in games if g.kind == "image"]
    others = [g for g in games if g.kind == ""]
    folders = [g for g in games if g.kind == "program"]
    steps: list[str] = []
    targets: list[str] = []
    maybe_chd = False
    if cd:
        sheets = "/".join(f".{s}" for s in sorted({g.ext for g in cd}))
        make = (f"make a .chd of {'each of ' if len(cd) != 1 else ''}{the(cd, 'CD game')} "
                f"(chdman createcd -i <its {sheets}> -o <game>.chd)")
        whose = "its" if len(cd) == 1 else "each one's"
        unpack = f"{whose} {sheets} and track files beside its archive"
        if chd is False:
            steps.append(f"unpack {theirs(cd, 'CD game')} {sheets} and track files {beside(cd)}")
            targets += sorted({g.ext for g in cd})
        elif chd:
            steps.append(make)
            targets.append("chd")
        else:
            steps.append(f"{make} if {name} reads .chd, else unpack {unpack}")
            targets.append("chd")
            maybe_chd = True
    if ccd:
        steps.append(f"unpack {theirs(ccd, 'CloneCD game')} .ccd, .img and .sub {beside(ccd)} "
                     "(chdman can't read .ccd)")
        targets.append("ccd")
    if images:
        exts = sorted({g.ext for g in images})
        steps.append(f"unpack the {'/'.join('.' + e for e in exts)} of {the(images, 'game')} {beside(images)}")
        targets += exts
    if others:
        other = "the other " if steps else "the "
        steps.append(f"unpack {other}{'game' if len(others) == 1 else f'{len(others)} games'} "
                     f"{beside(others)}, in a form {name} reads")
    text = "; ".join(steps)
    text = (text[:1].upper() + text[1:] + ", named as the archive is") if text else ""
    if text and note:
        text += f" ({note})"
    unpacked = [g for g in games if g.kind != "program"]
    if targets:
        missing = [t for t in targets if t not in src.exts]
        if missing:
            text += f". Add {', '.join(missing)} to Rom_Extension in {src.ext_where or src.ini}"
            if maybe_chd and missing == ["chd"]:
                text += " if you make .chd files"
    arch = sorted({g.archive.suffix.lstrip('.').lower() for g in unpacked})
    first = min((src.exts.index(a) for a in arch if a in src.exts), default=0)
    # The game's new file has to come before its archive in RL's order, or the archive keeps winning
    # (with 7z on, RL puts 7z_Extensions in front of Rom_Extension unless they're in it already).
    if others or any(t not in src.exts or src.exts.index(t) > first for t in targets):
        text += (f". Then move {'each archive' if len(unpacked) != 1 else 'the archive'} out of Rom_Path: "
                 f"RocketLauncher tries {'/'.join('.' + a for a in arch)} first, so an archive keeps winning "
                 "while it's there")
    if folders:
        keep_text = _unpack_keep_fix(group, look, len(folders))
        text += (". " if text else "") + f"For {the(folders, 'game folder')}: " + \
            keep_text[:1].lower() + keep_text[1:]
    return text


def _unpack_wait(game: _UnpackGame) -> int:
    """Seconds RocketLauncher's unpack of *game* takes, roughly."""
    return max(1, round(game.size / _UNPACK_BYTES_PER_S))


def _unpack_group_check(wheel: str, group: _UnpackGroup, look: _UnpackLook) -> Optional[tuple[Check, int]]:
    """The finding for *wheel*'s big games on one emulator, and how many games
    it names; None when they stay unpacked after their first start."""
    if not group.games:
        return None
    src = group.src
    why, stay = _unpack_again(look, src.system, group.code)
    if not why:
        return None
    extract = look.extract_dir(src.system)
    listed = look.look.listing(extract) if extract is not None else None
    unpacked = set(listed[1]) if listed is not None else set()
    kept = [g for g in group.games if g.rom_name.lower() in unpacked]
    if len(kept) > max(stay, 1):
        return None  # more stay unpacked than the clean-up keeps: the module skips it
    games = sorted((g for g in group.games if g not in kept), key=lambda g: (-g.size, g.name.lower()))
    if not games:
        return None
    n = len(games)
    rows = [f"{g.name} ({'' if g.exact else 'archive '}{_human_size(g.size)})" for g in games]
    lo, hi = _unpack_wait(games[-1]), _unpack_wait(games[0])
    span = f"{hi} s" if lo == hi else f"{lo}-{hi} s each"
    waits = f"about {span}" if all(g.exact for g in games) else f"at least {span}"
    detail = (f"{n} game{'s are' if n != 1 else ' is'} unpacked{f' into {extract}' if extract else ''} "
              f"at every start, {waits} ({why}): {_some(rows, 3)}")
    twins = [g for g in games if g.twin]
    if twins:
        exts = "/".join(sorted({"." + g.twin for g in twins}))
        detail += (f"; {len(twins)} already {'have' if len(twins) != 1 else 'has'} an unpacked copy ({exts}) "
                   f"beside the archive, which RocketLauncher never reaches: {_some([g.name for g in twins], 3)}")
    name = src.emulator or "no emulator"
    if src.system.lower() != wheel.lower():
        name += f" ({src.system}'s settings)"
    status = Status.WARN if games[0].size >= _UNPACK_WARN_BYTES else Status.INFO
    return Check(name=name, status=status, detail=detail, fix=_unpack_fix(group, look, games)), n


# ─── kept games RocketLauncher's own code can still lose ────────────────────
#
# A wheel that keeps its games unpacked (DOSBox, MUGEN, OpenBOR, Xbox, 3DS)
# leaves out or skips the module's own 7zCleanUp(), but RocketLauncher's shared
# code calls it too: ScriptError() in Lib\Shared.ahk on every error that ends a
# start, and Lib\Fade.ahk when a key interrupts the fade-in while 7-Zip
# unpacks.  With sevenZGamesToKeep a number (7z_Games_to_Keep) it deletes all
# but that many of the newest folders in 7z_Extract_Path; blank, with
# 7z_Delete_Temp=true, the folder of the game being started.  RocketLauncher
# writes its settings above the module's code ("BuildScript - User Variables"
# in RocketLauncher.log), so a module's own sevenZGamesToKeep := "" covers only
# what runs after it, and above StartModule() it covers everything.

_KEPT_ERROR = "a script error during a start (ScriptError() in Lib\\Shared.ahk)"
_KEPT_FADE = "a key that interrupts the fade-in while 7-Zip unpacks (Fade_Interrupt_Key, in Lib\\Fade.ahk)"
_KEPT_DELETED = "Kept games ("      # + "<emulator>)": the clean-up can delete them
_KEPT_NAMES = "Kept game names ("   # + "<emulator>)": a reused folder loses the game's name
# How a module starts a kept game itself, as the fix for a blank name.
_KEPT_START_ITSELF = ("before 7z(), when the game's program is in its kept folder, point romPath at that folder "
                      "and set romExtension to the program's extension, so 7z() sees no archive")


def _kept_marks(code: str) -> tuple[Optional[int], Optional[int], Optional[int]]:
    """Where the module's *code* (:func:`_ahk_code`) first sets
    ``sevenZGamesToKeep`` blank, calls ``StartModule()`` and calls ``7z()``:
    offsets, None for what it doesn't do."""
    import re

    guard = next((m.start() for m in re.finditer(r"(?m)^[ \t]*sevenzgamestokeep[ \t]*:?=[ \t]*(.*?)[ \t]*$", code)
                  if not m.group(1).strip('"').strip()), None)
    start = re.search(r"(?<![\w.])startmodule\s*\(\s*\)", code)
    first = re.search(r"(?<![\w.])7z\s*\(", code)
    return guard, start.start() if start else None, first.start() if first else None


def _kept_name_lost(look: _RomLookup, src: _RomSource, code: str) -> bool:
    """Whether a kept game would start without its name: *src*'s system has
    ``Skipchecks=Rom Extension`` and the module (its *code*) uses ``romName``
    after its first ``7z()`` call without starting a kept game itself first
    (setting ``romExtension``, so ``7z()`` sees no archive).

    When ``7z()`` reuses an unpacked folder whose size matches the archive's, it
    sets the name to the file it found in the archive by ``Rom_Extension``,
    blank when there is none; a fresh unpack keeps the name on such a wheel
    (``Lib\\7z.ahk``), so the game starts the first time only."""
    import re

    if look.launch_settings(src.system)[0].strip().lower() != "rom extension":
        return False
    first = re.search(r"(?<![\w.])7z\s*\(", code)
    if first is None or re.search(r"(?<![\w.])romextension\s*:=", code[:first.start()]):
        return False
    after = code.find("\n", first.end())
    return after >= 0 and re.search(r"(?<![\w.])romname(?!\w)", code[after:]) is not None


def _unpack_kept_checks(wheel: str, group: _UnpackGroup, look: _UnpackLook) -> list[Check]:
    """Findings for *wheel*'s games on one emulator when they stay unpacked
    after their first start: RocketLauncher's own clean-up can still delete
    them (``Kept games``), or a kept game starts without its name (``Kept
    game names``).  Empty when they are safe, or aren't kept.

    Its games count as kept when the module's own clean-up leaves them (it
    never calls ``7zCleanUp()``, or the settings make that delete nothing) and
    the module sets ``sevenZGamesToKeep := ""`` or some are unpacked already,
    or when more are unpacked than the clean-up keeps (the module skips it by
    a setting).  ``7z_Games_to_Keep`` counts only when the folders it would
    delete are there, and a module that sets ``sevenZGamesToKeep`` to a number
    decides on its own."""
    import re

    src, rl = group.src, look.look
    why, stay = _unpack_again(look, src.system, group.code)
    guard, start, first = _kept_marks(group.code)
    extract = look.extract_dir(src.system)
    listed = rl.listing(extract) if extract is not None else None
    kept = len(group.names & set(listed[1])) if listed is not None else 0
    if not ((not why and (guard is not None or kept)) or kept > max(stay, 1)):
        return []
    name = src.emulator or "no emulator"
    if src.system.lower() != wheel.lower():
        name += f" ({src.system}'s settings)"
    module = group.module.name if group.module is not None else "the module"
    general = rl.settings_dir / "RocketLauncher.ini"
    keep = look.games_to_keep()
    delete = rl.rl_setting(src.system, "7z", "7z_delete_temp", "true").lower() == "true"
    # A module that sets its own count of unpacked games decides on its own.
    numbered = guard is None and re.search(r"(?m)^[ \t]*sevenzgamestokeep[ \t]*:?=", group.code) is not None
    problems: list[str] = []
    steps: list[str] = []
    if not numbered and keep.isdigit() and (guard is None or (start is not None and guard > start)):
        where, folders = look.cleanup_folders(src.system)
        n = int(keep)
        if folders > n:
            newest = "newest" if n == 1 else f"{n} newest"
            deleted = (f"all {folders} unpacked folders in {where}" if not n
                       else f"all but the {newest} of the {folders} unpacked folders in {where}")
            if guard is None:
                problems.append(f"RocketLauncher's own code runs 7zCleanUp() on {_KEPT_ERROR} and on {_KEPT_FADE}, "
                                f"whatever {module} does, and 7z_Games_to_Keep={n} in {general} makes it delete "
                                f"{deleted}")
                steps.append(f"put sevenZGamesToKeep := \"\" above StartModule() in {module}")
            else:
                paths = "a script error in StartModule() or before that line (ScriptError() in Lib\\Shared.ahk)"
                if first is not None and guard > first:
                    paths += f" or {_KEPT_FADE}"
                problems.append(f"{module} sets sevenZGamesToKeep := \"\" only after StartModule(), so {paths} still "
                                f"runs 7zCleanUp() with 7z_Games_to_Keep={n} in {general}, which deletes {deleted}")
                steps.append(f"move sevenZGamesToKeep := \"\" in {module} above StartModule()")
    if delete and not numbered and (guard is not None or not keep.isdigit()):
        blank = f"{module}'s sevenZGamesToKeep" if guard is not None else "7z_Games_to_Keep"
        problems.append(f"with {blank} blank and 7z_Delete_Temp=true, a script error after 7z() has unpacked or "
                        "reused a game (ScriptError() in Lib\\Shared.ahk runs 7zCleanUp()) deletes that game's folder")
    found: list[Check] = []
    if problems:
        if delete:
            own = rl.settings_dir / src.system / "RocketLauncher.ini"
            steps.append(f"set 7z_Delete_Temp=false under [7z] in {own}")
        fix = "; ".join(steps)
        fix = fix[:1].upper() + fix[1:]
        if any(s.startswith(("put", "move")) for s in steps):
            fix += (". RocketLauncher writes its settings above the module's code, so the module's line overrides "
                    "7z_Games_to_Keep only from where it stands")
        found.append(Check(name=f"{_KEPT_DELETED}{name})", status=Status.WARN, detail="; ".join(problems), fix=fix))
    if _kept_name_lost(rl, src, group.code):
        found.append(Check(
            name=f"{_KEPT_NAMES}{name})", status=Status.WARN,
            detail=("with Skipchecks=Rom Extension, 7z() keeps a game's name (romName) only when it unpacks the game: "
                    "when it reuses a kept folder whose size matches the archive's, the name becomes that of the "
                    "file it finds in the archive by Rom_Extension, blank when there is none (Lib\\7z.ahk). "
                    f"{module} uses romName after 7z(), so from a kept game's second start it can look for the "
                    "game under the wrong name and fail to start it"),
            fix=(f"Start a kept game straight from its folder in {module}: {_KEPT_START_ITSELF}. 7z() then keeps "
                 "the name, and skips the size check that unpacks a game again when its own log has made its "
                 "folder smaller than the archive"),
        ))
    return found


def _unpack_child_kind(child: Check) -> str:
    """Which finding a wheel's node holds in *child*: ``"spare"`` (archives
    never started), ``"deleted"`` / ``"names"`` (:func:`_unpack_kept_checks`)
    or ``"slow"`` (big games unpacked at every start)."""
    if child.name == "Archives never started":
        return "spare"
    if child.name.startswith(_KEPT_DELETED):
        return "deleted"
    if child.name.startswith(_KEPT_NAMES):
        return "names"
    return "slow"


def _human_size(n: int) -> str:
    """Bytes as ``2.5 GB`` / ``300 MB``."""
    return f"{n / 1024 ** 3:.1f} GB" if n >= 1024 ** 3 else f"{n / 1024 ** 2:.0f} MB"


def _wheel_unpacking(system: str, look: _UnpackLook, databases_dir: Path) -> Optional[Check]:
    """One wheel's node for :func:`check_unpack_at_start`; None when it has nothing to say."""
    from .rl_rom_paths import _RL_7Z_DEFAULT_EXTENSIONS, _split_rom_extensions

    rl = look.look
    overrides = rl.game_overrides(system)

    def unpacking(src: Optional[_RomSource]) -> bool:
        return src is not None and not src.stops and look.unpacks(src, look.module(src, ""))

    # Most wheels never unpack: skip their game lists (unless game modules could change that per game).
    own = rl.source(system)
    if not unpacking(own) and not any(
        unpacking(rl.source(other, emu) if other and other.lower() != system.lower()
                  else rl.source(system, emu) or own)
        for emu, other in overrides.values()
    ) and not look.game_modules():
        return None

    real_archives = _split_rom_extensions(_RL_7Z_DEFAULT_EXTENSIONS)
    games, raw = _wheel_games(system, databases_dir)
    groups: dict[tuple[str, str], _UnpackGroup] = {}
    spares: dict[str, tuple[str, Path, int, str]] = {}  # path → (game, archive, bytes, ext RL starts)
    for name in games:
        src, _other = rl.game_source(system, name, overrides)
        if src is None or src.stops or not src.checkable():
            continue  # RL stops first (the ROM paths check), or it can't be checked on this OS
        rl_name = raw.get(name, name)  # RL gets the XML name exactly as written
        module = look.module(src, rl_name)
        if not look.unpacks(src, module):
            continue  # 7z is off, or the module hands the archive to the emulator as it is
        picked = rl.pick(src, rl_name)
        if picked is None:
            continue
        archives = look.archive_exts(src.system)
        low = picked.rom_name.lower()
        started = f"{low}.{picked.ext}" if picked.ext else low
        for _el, folder in src.folders:
            lst = rl.listing(folder) if folder is not None else None
            for ext in archives if lst is not None else ():
                real = lst[0].get(f"{rl_name.lower()}.{ext}") if ext in real_archives else None
                if real is None or (folder == picked.rom_dir and real.lower() == started):
                    continue
                spares.setdefault(os.path.normcase(str(folder / real)),
                                  (name, folder / real, look.sizes(folder).get(real.lower(), 0), picked.ext))
        if picked.ext not in archives:
            continue
        lst = rl.listing(picked.rom_dir)
        real = lst[0].get(started) if lst is not None else None
        if real is None:
            continue  # a folder named like the archive
        key = (src.system.lower(), src.emulator.lower())
        group = groups.get(key)
        if group is None:
            group = groups[key] = _UnpackGroup(src, module, look.code(module))
            group.keep = _unpack_emulator(group)[0]
        group.names.add(picked.rom_name.lower())
        archive = picked.rom_dir / real
        packed = look.sizes(picked.rom_dir).get(real.lower(), 0)
        # A game folder's fix doesn't depend on what's inside, and a MUGEN build
        # can hold thousands of files: open its archive only when its size decides.
        peek = packed >= _UNPACK_PEEK_BYTES and not (group.keep and packed >= _UNPACK_LIST_BYTES)
        files = look.files(archive) if peek else None
        size = sum(s for _n, s in files) if files else packed
        if size < _UNPACK_LIST_BYTES:
            continue
        kind, ext = _unpack_kind(files) if files else ("", "")
        twin = next((e for e in src.exts if e and e not in archives and f"{low}.{e}" in lst[0]), "")
        group.games.append(_UnpackGame(name, picked.rom_name, archive, size, bool(files), kind, ext, twin))

    node = Check(name=system, status=Status.OK)
    notes = []
    slow = 0
    for group in groups.values():
        found = _unpack_group_check(system, group, look)
        if found is not None:
            node.children.append(found[0])
            slow += found[1]
        node.children.extend(_unpack_kept_checks(system, group, look))
    if slow:
        notes.append(f"{slow} big game{'s' if slow != 1 else ''} unpacked at every start")
    kinds = {_unpack_child_kind(c) for c in node.children}
    if "deleted" in kinds:
        notes.append("RocketLauncher's own clean-up can delete its kept games")
    if "names" in kinds:
        notes.append("kept games can start without their name")
    if spares:
        found = sorted(spares.values(), key=lambda s: s[1].name.lower())
        total = sum(s[2] for s in found)
        started = "/".join(sorted({"." + s[3] for s in found if s[3]}))
        node.children.append(Check(
            name="Archives never started", status=Status.INFO,
            detail=(f"{len(found)} archive{'s' if len(found) != 1 else ''} ({_human_size(total)}) "
                    f"sit{'s' if len(found) == 1 else ''} in Rom_Path "
                    f"beside a file of the same game that RocketLauncher starts first ({started}): "
                    f"{_some([s[1].name for s in found], 3)}"),
            fix="Check that no other wheel starts them (a wheel that shares the folder), then move them out "
                "of Rom_Path",
        ))
        notes.append(f"{len(found)} archive{'s' if len(found) != 1 else ''} never started")
    if not node.children:
        return None
    node.detail = "; ".join(notes)
    node.status = _worst(c.status for c in node.children)
    return node


def check_unpack_at_start(config: Config) -> Check:
    """Big games RocketLauncher unpacks from an archive at every start.

    With ``7z_Enabled=true`` (``Settings\\<System>\\RocketLauncher.ini``, else
    ``Global RocketLauncher.ini``) RocketLauncher tries ``7z_Extensions`` in
    front of the wheel's ``Rom_Extension``, and a module that calls ``7z()``
    has it unpack the archive into ``7z_Extract_Path`` before the emulator
    starts.  When the module also calls ``7zCleanUp()``, that folder goes again
    when the game closes (``7z_Delete_Temp=true``), or with all but the newest
    ``7z_Games_to_Keep`` (``Settings\\RocketLauncher.ini``, unless the module
    sets ``sevenZGamesToKeep`` itself), so every start waits for the unpack:
    about a minute for a 2.5 GB disc image.

    Each game is followed to the file RocketLauncher starts (``Games.ini``
    ``Emulator=`` / ``System=``, every ``Rom_Path`` folder, the extensions in
    order).  An archive whose files come to 256 MB or more (read from its
    index; zip, and 7z / rar with ``py7zr`` / ``rarfile``, else its own size)
    is listed per wheel and emulator: WARN from 1 GB, else INFO.  The fix
    follows what the archive holds and what the emulator reads: a ``.chd`` of
    a CD game (``chdman createcd``) where the emulator reads them, else its
    sheet and tracks; the one image (``.iso``, ``.cdi``, ``.nds``…) unpacked
    beside the archive; game folders (a program inside, or DOSBox, MUGEN,
    OpenBOR, Cxbx, PCLauncher) kept unpacked.  It says when the new file's
    extension is missing from ``Rom_Extension``, and when the archive must
    move out of ``Rom_Path`` because RocketLauncher tries it first.  Games
    already unpacked in the extract folder aren't listed, and an emulator with
    more of them there than the clean-up keeps (a module that skips
    ``7zCleanUp()`` by a setting) not at all.

    Archives beside a file of the same game that RocketLauncher starts first
    (a ``.zip`` beside the ``.gz`` or ``.iso``) are never used: INFO.

    Games a wheel keeps unpacked can still be lost (:func:`_unpack_kept_checks`),
    a WARN: RocketLauncher's shared code calls ``7zCleanUp()`` itself, on a
    script error during a start and when a key interrupts the fade-in while
    7-Zip unpacks.  ``7z_Games_to_Keep`` then deletes all but the newest
    folders in ``7z_Extract_Path`` unless the module sets
    ``sevenZGamesToKeep := ""`` above ``StartModule()`` (RocketLauncher's
    settings come before the module's code), and ``7z_Delete_Temp=true``
    deletes the game being started.  On a ``Skipchecks=Rom Extension`` wheel a
    kept folder that ``7z()`` reuses loses the game's name, which a module that
    doesn't start kept games itself goes on to use.  Wheels switched off on
    the Main Menu are capped at INFO.  Diagnosis only.
    """
    from .rocketlauncher import SKIP_GENERATE_CONFIG

    name = "Games unpacked at start"
    if not config.hyperspin_dir or not Path(config.hyperspin_dir).is_dir():
        return Check(name=name, status=Status.INFO, detail="hyperspin_dir not configured; skipping")
    if not config.rocketlauncher_dir:
        return Check(name=name, status=Status.INFO, detail="rocketlauncher_dir not configured; skipping")

    mm_path = Path(config.hyperspin_dir) / "Databases" / "Main Menu" / "Main Menu.xml"
    look = _UnpackLook(_RomLookup(Path(config.rocketlauncher_dir)))
    hidden = _hidden_main_menu_wheels(mm_path)
    parent = Check(name=name, status=Status.OK)
    for system in _main_menu_wheels(mm_path):
        if system in SKIP_GENERATE_CONFIG:
            continue
        node = _wheel_unpacking(system, look, config.databases_dir)
        if node is None:
            continue
        if system in hidden:
            node.name = f"{system} (hidden on the Main Menu)"
            _cap_at_info(node)
        parent.children.append(node)
    if not parent.children:
        parent.detail = "no big game on the Main Menu's wheels is unpacked at every start"
        return parent

    def wheels(kind: str) -> list[str]:
        return [c.name for c in parent.children if any(_unpack_child_kind(ch) == kind for ch in c.children)]

    slow, deleted, names = wheels("slow"), wheels("deleted"), wheels("names")
    spare = len(wheels("spare"))
    parts = []
    if slow:
        parts.append(f"{len(slow)} wheel{'s wait' if len(slow) != 1 else ' waits'} for RocketLauncher to unpack "
                     f"big games at every start ({', '.join(slow)})")
    if deleted:
        parts.append(f"{len(deleted)} wheel{'s' if len(deleted) != 1 else ''} can lose the games "
                     f"{'they keep' if len(deleted) != 1 else 'it keeps'} unpacked to RocketLauncher's own clean-up "
                     f"({', '.join(deleted)})")
    if names:
        parts.append(f"{len(names)} wheel{'s start' if len(names) != 1 else ' starts'} kept games without their "
                     f"name ({', '.join(names)})")
    if spare:
        parts.append(f"{spare} wheel{'s have' if spare != 1 else ' has'} archives RocketLauncher never starts")
    parent.detail = "; ".join(parts)
    parent.status = _worst(c.status for c in parent.children)
    return parent


def check_coin_start(config: Config) -> Check:
    """Games on the Main Menu's wheels that can't take a coin or start from a key.

    MAME and Supermodel keep one binding per input, and a game's own settings
    replace the folder-wide ones.  A game set up for a wheel, pad or gun can
    bind Coin 1 or 1 Player Start to that device's buttons only, so on a
    keyboard-encoder panel it boots but nothing inserts a coin or starts it.
    MAME also saves a game's cfg as it exits and writes
    ``JOYCODE_n_UNKNOWN_*`` for a device that's gone, losing the binding.

    A game is a WARN when its own binding has no key while the folder-wide one
    has, or names only a device that's gone (see :mod:`spindoctor.coin_start`).
    A folder-wide binding with no key is INFO (a joystick-encoder panel works
    that way), or a WARN when it names a lost device.  Hidden wheels and MESS
    console wheels are skipped.  A wheel whose RocketLauncher MAME module
    parameters give it its own ``-cfg_directory`` or ``-ctrlr`` is read from
    those (:func:`spindoctor.coin_start.wheel_mame_options`).  Diagnosis only.
    """
    from .coin_start import LABELS, PORTS, check_game, inputs_for, wheel_mame_options
    from .ledblinky_profiles import MESS_DRIVERS, MESS_PER_GAME_DRIVER
    from .rl_rom_paths import _resolve_rom_path

    name = "Coin/Start"
    if not config.rocketlauncher_dir:
        return Check(name=name, status=Status.INFO,
                     detail="rocketlauncher_dir not configured; skipping")
    mm_path = Path(config.hyperspin_dir) / "Databases" / "Main Menu" / "Main Menu.xml"
    hidden = {w.lower() for w in _hidden_main_menu_wheels(mm_path)}
    wheels = [w for w in _main_menu_wheels(mm_path) if w.lower() not in hidden]
    rl = _RomLookup(Path(config.rocketlauncher_dir))
    mess_systems = {s.lower() for s in (*MESS_DRIVERS, *MESS_PER_GAME_DRIVER)}

    defaults: dict[str, str] = {}
    readers: dict[tuple[Path, str, str], object] = {}
    found_readers: dict[tuple[str, str], tuple] = {}

    def default_emulator(system: str) -> str:
        if system not in defaults:
            found = rl.system(system)
            defaults[system] = found[2][found[1]].get("default_emulator", "") if found else ""
        return defaults[system]

    def reader_for(emulator: str, system: str):
        """``(reader, emulator name, the wheel's own MAME options)`` for games
        *system* launches with *emulator*."""
        if not emulator or system.lower() in mess_systems:
            return None, "", ""
        key = (emulator.lower(), system.lower())
        if key in found_readers:
            return found_readers[key]
        found = rl.system(system)
        data = found[2] if found else {}
        # Like RL, use the local emulator section when present, even if empty.
        section = data.get(emulator.lower(), rl.global_emus.get(emulator.lower(), {}))
        raw = next((section[k] for k in _EMU_PATH_KEYS if section.get(k)), "")
        path = _resolve_rom_path(raw, rl.rl_dir) if raw else None
        if path is None:
            found_readers[key] = (None, "", "")
            return found_readers[key]
        own = wheel_mame_options(rl, path.parent, path.name, system, emulator) if path.parent.is_dir() else ""
        identity = (path.parent, path.name.lower(), own)
        if identity not in readers:
            readers[identity] = (inputs_for(path.parent, path.name, own)
                                 if path.parent.is_dir() else None)
        found_readers[key] = (readers[identity], emulator, own)
        return found_readers[key]

    # Reader identity includes the executable (MAME and HBMAME may share a
    # folder) and the wheel's own cfg folder and ctrlr file.
    groups: dict[object, dict] = {}
    for wheel in wheels:
        overrides = rl.game_overrides(wheel)
        if reader_for(default_emulator(wheel), wheel)[0] is None and not any(
                reader_for(emu or default_emulator(other or wheel), other or wheel)[0] is not None
                for emu, other in overrides.values()):
            continue  # no game on this wheel launches with MAME or Supermodel
        games, _ = _wheel_games(wheel, config.databases_dir)
        for game in games:
            emu, other = overrides.get(game.lower(), ("", ""))
            system = other or wheel
            reader, emulator, own = reader_for(emu or default_emulator(system), system)
            if reader is None:
                continue
            g = groups.setdefault(reader, {"emulators": [], "wheels": [], "games": {},
                                          "reader": reader, "own": own})
            for key, value in (("emulators", emulator), ("wheels", wheel)):
                if value not in g[key]:
                    g[key].append(value)
            if game.lower() not in g["games"]:
                g["games"][game.lower()] = (game, check_game(reader, game))

    parent = Check(name=name, status=Status.OK)
    checked, bad = 0, set()
    for identity, g in groups.items():
        reader, games = g["reader"], list(g["games"].values())
        checked += len(games)
        node = Check(name=" / ".join(g["emulators"]) + (f" ({g['own']})" if g["own"] else ""),
                     status=Status.OK)
        wheels_text = ", ".join(g["wheels"])
        findings = [f for _, f in games if f is not None]
        if findings:
            bad.update((identity, f.game.lower()) for f in findings)
            findings.sort(key=lambda f: (not any(b.lost for b in f.bindings.values()),
                                         f.game.lower()))
            listed = ", ".join(f.text() for f in findings[:5])
            more = f", and {len(findings) - 5} more" if len(findings) > 5 else ""
            node.children.append(Check(
                name="games", status=Status.WARN,
                detail=(f"{len(findings)} of {len(games)} games have a Coin or Start binding "
                        f"of their own that no key can press: {listed}{more}"),
                fix=reader.fix(),
            ))
        for port in PORTS:
            wide = reader.folder_binding(port)
            if wide.has_key:
                continue
            without = [game for game, _ in games if reader.game_binding(game, port) is None]
            affected = len(without)
            if not affected:
                continue
            label = LABELS[port]
            n_games = f"{affected} game{'s' if affected != 1 else ''}"
            if wide.lost:
                bad.update((identity, game.lower()) for game in without)
                verb = "take a coin" if port == "COIN1" else "start"
                node.children.append(Check(
                    name=wide.source, status=Status.WARN,
                    detail=(f"{label} is bound to a device MAME no longer finds ({wide.seq}), "
                            f"so {n_games} without a binding of their own can't {verb} "
                            "from any button"),
                    fix=f"with MAME closed, bind {label} again in {wide.source}, or in "
                        "MAME's menu (Tab > Input (general))",
                ))
            else:
                node.children.append(Check(
                    name=wide.source, status=Status.INFO,
                    detail=(f"{label} has no key ({wide.why()}: {wide.seq}): fine for a "
                            f"joystick-encoder panel, but a keyboard panel can't use {label} "
                            f"in {n_games}"),
                ))
        if reader.limits:
            node.children.append(Check(name="coverage", status=Status.INFO,
                                       detail="; ".join(reader.limits)))
        if node.children:
            node.detail = f"{len(games)} game{'s' if len(games) != 1 else ''} on {wheels_text}"
            node.status = _worst(c.status for c in node.children)
            parent.children.append(node)

    if not groups:
        parent.detail = "no MAME or Supermodel games on the Main Menu's wheels"
    elif not parent.children:
        parent.detail = (f"{checked} MAME / Supermodel games: each can take a coin "
                         "and start from a key")
    elif bad:
        parent.detail = (f"{len(bad)} of {checked} MAME / Supermodel games can't take a coin "
                         "or start from a key")
    elif any(g["reader"].limits for g in groups.values()):
        parent.detail = f"{checked} MAME / Supermodel games; see per-emulator coverage limits"
    else:
        parent.detail = (f"{checked} MAME / Supermodel games; some folder-wide bindings "
                         "have no key (fine for a joystick-encoder panel)")
    parent.status = _worst(c.status for c in parent.children)
    return parent


def _mame_emulator_folders(config: Config) -> dict[tuple[Path, str], list[str]]:
    """``(folder, exe)`` -> RocketLauncher emulator names, for each MAME-family build.

    An emulator counts when its ``Emu_Path`` names an existing ``mame*`` or
    ``hbmame*`` program (MAME, HBMAME and builds named after them, as the
    Coin/Start check reads them), from ``Global Emulators.ini`` and each
    system's own ``Emulators.ini``; when neither has one, the folders one
    level under ``emulators_dir`` holding such a program (no names).
    """
    def mame(name: str) -> bool:
        return name.lower().startswith(("mame", "hbmame"))

    found: dict[tuple[Path, str], list[str]] = {}
    for section, exe, candidates in _rl_emulator_entries(config):
        if not mame(exe):
            continue
        candidate = next((c for c in candidates if c.is_file()), None)
        if candidate is not None:
            names = found.setdefault((candidate.parent, candidate.name), [])
            if section not in names:
                names.append(section)
    if not found and config.emulators_dir:
        for folder in _subfolders(Path(config.emulators_dir)):
            try:
                with os.scandir(folder) as it:
                    exes = sorted(e.name for e in it if e.is_file() and mame(e.name)
                                  and e.name.lower().endswith(".exe"))
            except OSError:
                continue
            if exes:
                found[(folder, exes[0])] = []
    return found


def check_mame_key_maps(config: Config) -> Check:
    """MAME key maps that a crash while saving has emptied, or will.

    MAME saves ``cfg\\default.cfg`` as every game exits, and a crash while it
    does leaves the file at 0 bytes.  The next run ignores it and starts from
    MAME's own keys (5, 1, Ctrl / Alt / Space), then saves an empty map, so
    the panel's map is gone while every launch still works (see
    :mod:`spindoctor.mame_keymaps`).  Per MAME folder RocketLauncher lists:

    * ``default.cfg`` of 0 bytes, or one MAME can't read: WARN.
    * No key map in ``default.cfg`` (or none there) while ``ctrlr\\default.cfg``
      or ``cfg\\default.BAK.cfg`` holds one MAME never reads (``mame.ini``'s
      ``ctrlr`` doesn't name it): WARN, the map was probably lost.  With no
      such copy, an empty map is fine: MAME's own keys or each game's cfg.
    * MAME 0.145-0.179 with pad codes in ``default.cfg`` that it can place
      only while that pad is connected: WARN, it crashes saving them.
    * Game cfgs of 0 bytes (the same crash while saving a game's own
      settings): INFO.

    A cfg folder that a visible wheel's own MAME parameters point MAME at
    (RocketLauncher's MAME module, :func:`spindoctor.coin_start.wheel_mame_options`)
    is listed as well, with that wheel's ctrlr file.  Diagnosis only.
    """
    from .coin_start import _mame_options, _mame_path
    from .mame_keymaps import exe_product_version, read_key_maps

    name = "MAME key maps"
    folders = _mame_emulator_folders(config)
    if not folders:
        return Check(name=name, status=Status.INFO, detail="no MAME or HBMAME emulator found")

    # (folder, exe, the wheel's own options, node name): each folder as its
    # mame.ini sets it, then the other cfg folders wheels point it at.
    targets = [(folder, exe, "", f"{', '.join(emulators) or folder.name}: {folder}")
               for (folder, exe), emulators in folders.items()]
    if config.hyperspin_dir and config.rocketlauncher_dir:
        for (folder, _exe, own), g in _mame_wheel_games(config, with_games=False).items():
            cfg_dirs = {_mame_path(_mame_options(folder, g["exe"], params).get("cfg_directory") or "cfg",
                                   folder) for params in ("", own)}
            if own and len(cfg_dirs) == 2:
                targets.append((folder, g["exe"], own, f"{' / '.join(g['emulators'])} ({own}): {folder}"))

    parent = Check(name=name, status=Status.OK)
    warned_folders: set[tuple[str, str]] = set()
    for folder, exe, own, label in targets:
        maps = read_key_maps(folder, exe, own)
        default = maps.default
        node = Check(name=label, status=Status.OK)
        restore = ""
        if maps.spares:
            spare = maps.spares[0]
            restore = (f"With MAME closed, copy {spare.label} over {default.label} ({spare.ports} "
                       "bindings), start and quit one game, and check that the file still holds them")
            if spare.unplaceable and maps.crashes_saving:
                restore += (f"; first take {_some(spare.unplaceable)} out of the copy (each with the "
                            f"OR before it): MAME {maps.version} crashes saving them when the pad "
                            "isn't connected")
        else:
            restore = (f"With MAME closed, put the panel's key map back in {default.label} from a "
                       "backup, or set the keys again in MAME's menu (Tab > Input (general))")
        controller = maps.controller if maps.controller is not None and maps.controller.has_map else None
        if controller is not None:
            keys = f"only the map in {controller.label} ({maps.ctrlr_from})"
        else:
            keys = "MAME's own keys (5 coin, 1 start, Ctrl / Alt / Space)"
        lost = f"the next run ignores it, starts from {keys} and saves an empty map at exit"

        if default.path is not None and default.size == 0:
            node.children.append(Check(
                name=default.label, status=Status.WARN,
                detail=f"0 bytes: MAME crashed while saving it, so {lost}",
                fix=restore))
        elif default.path is not None and not default.loads:
            node.children.append(Check(
                name=default.label, status=Status.WARN,
                detail=("MAME can't read it (no <mameconfig> with a \"default\" system), so MAME "
                        f"ignores it, starts from {keys} and saves an empty map over it at exit"),
                fix=restore))
        elif not default.has_map and maps.spares and controller is None:
            spare = maps.spares[0]
            where = "isn't there" if default.path is None else "holds no key map"
            ctrlr = (f"{maps.ctrlr_from} is blank" if not maps.controller_option
                     else f"{maps.ctrlr_from} names {maps.controller_option}")
            node.children.append(Check(
                name=default.label, status=Status.WARN,
                detail=(f"{where}, while {spare.label} holds {spare.ports} bindings MAME never "
                        f"reads ({ctrlr}): the panel's map was probably lost, and MAME uses its "
                        "own keys"),
                fix=restore))

        if default.has_map and default.unplaceable and maps.crashes_saving:
            node.children.append(Check(
                name=f"{default.label} pad codes", status=Status.WARN,
                detail=(f"MAME {maps.version} can place {_some(default.unplaceable)} only while "
                        "their pad is connected; without it, MAME crashes saving this file as "
                        f"the game exits, leaving it 0 bytes, and {lost}"),
                fix=(f"With MAME closed, take those codes out of {default.label} (each with the OR "
                     "before it), keeping the keys, or connect the pad before MAME starts")))

        if maps.empty_games:
            n = len(maps.empty_games)
            node.children.append(Check(
                name="game cfgs", status=Status.INFO,
                detail=(f"{n} game cfg file{'s are' if n != 1 else ' is'} 0 bytes "
                        f"({_some(maps.empty_games, 5)}): MAME crashed while saving "
                        f"{'them' if n != 1 else 'it'}, so those games start from "
                        f"{default.label} and their own settings are gone")))

        if node.children:
            version = maps.version or exe_product_version(folder / exe)
            node.detail = f"{exe}, MAME {version}" if version else exe
            node.status = _worst(c.status for c in node.children)
            parent.children.append(node)
            if node.status == Status.WARN:
                warned_folders.add((os.path.normcase(str(folder)), exe.lower()))

    total = len({(os.path.normcase(str(folder)), exe.lower()) for folder, exe, _, _ in targets})
    warned = len(warned_folders)
    plural = "s" if total != 1 else ""
    if warned:
        parent.detail = f"{warned} of {total} MAME folder{plural} lost or can lose the panel's key map"
    elif parent.children:
        parent.detail = f"{total} MAME folder{plural}: key maps fine; some game cfgs are empty"
    else:
        parent.detail = f"{total} MAME folder{plural}: no key map lost or at risk"
    parent.status = _worst(c.status for c in parent.children)
    return parent


def _mame_wheel_games(config: Config, with_games: bool = True) -> dict[tuple[Path, str, str], dict]:
    """``(folder, exe, own options)`` -> the games the Main Menu's visible wheels launch that way.

    Follows each wheel's ``Default_Emulator`` and its ``Games.ini`` overrides,
    as the Coin/Start check does, for ``mame*`` / ``hbmame*`` programs; MESS
    console wheels are skipped.  *own options* is the wheel's own cfg folder
    and ctrlr file (:func:`spindoctor.coin_start.wheel_mame_options`, "" =
    ``mame.ini``'s).  Each value has ``exe`` (as RocketLauncher names it),
    ``params`` (the own options), ``emulators`` and ``wheels`` (in order) and
    ``games`` (``{lower-case name: (name, [wheels])}``).  Without
    *with_games* no wheel's database is read and ``games`` stays empty.
    """
    from .coin_start import wheel_mame_options
    from .ledblinky_profiles import MESS_DRIVERS, MESS_PER_GAME_DRIVER

    mm_path = Path(config.hyperspin_dir) / "Databases" / "Main Menu" / "Main Menu.xml"
    hidden = {w.lower() for w in _hidden_main_menu_wheels(mm_path)}
    wheels = [w for w in _main_menu_wheels(mm_path) if w.lower() not in hidden]
    rl = _RomLookup(Path(config.rocketlauncher_dir))
    mess_systems = {s.lower() for s in (*MESS_DRIVERS, *MESS_PER_GAME_DRIVER)}
    defaults: dict[str, str] = {}
    programs: dict[tuple[str, str], Optional[tuple[Path, str]]] = {}

    def default_emulator(system: str) -> str:
        if system not in defaults:
            found = rl.system(system)
            defaults[system] = found[2][found[1]].get("default_emulator", "") if found else ""
        return defaults[system]

    def mame_program(emulator: str, system: str) -> Optional[tuple[Path, str]]:
        """``(MAME program, the wheel's own options)``, or None."""
        key = (emulator.lower(), system.lower())
        if key not in programs:
            path = None
            if emulator and system.lower() not in mess_systems:
                found = rl.system(system)
                data = found[2] if found else {}
                # Like RL, use the local emulator section when present, even if empty.
                section = data.get(emulator.lower(), rl.global_emus.get(emulator.lower(), {}))
                raw = next((section[k] for k in _EMU_PATH_KEYS if section.get(k)), "")
                path = _resolve_rom_path(raw, rl.rl_dir) if raw else None
                if path is not None and not (path.name.lower().startswith(("mame", "hbmame"))
                                             and path.parent.is_dir()):
                    path = None
            programs[key] = (None if path is None else
                             (path, wheel_mame_options(rl, path.parent, path.name, system, emulator)))
        return programs[key]

    out: dict[tuple[Path, str, str], dict] = {}

    def add(found: tuple[Path, str], emulator: str, wheel: str) -> dict:
        path, own = found
        g = out.setdefault((path.parent, path.name.lower(), own),
                           {"exe": path.name, "params": own, "emulators": [], "wheels": [], "games": {}})
        for key, value in (("emulators", emulator), ("wheels", wheel)):
            if value not in g[key]:
                g[key].append(value)
        return g

    for wheel in wheels:
        overrides = rl.game_overrides(wheel)
        if not with_games:
            for emu, other in [("", ""), *overrides.values()]:
                emulator = emu or default_emulator(other or wheel)
                found = mame_program(emulator, other or wheel)
                if found is not None:
                    add(found, emulator, wheel)
            continue
        if mame_program(default_emulator(wheel), wheel) is None and not any(
                mame_program(emu or default_emulator(other or wheel), other or wheel) is not None
                for emu, other in overrides.values()):
            continue  # no game on this wheel launches with MAME
        games, _ = _wheel_games(wheel, config.databases_dir)
        for game in games:
            emu, other = overrides.get(game.lower(), ("", ""))
            system = other or wheel
            emulator = emu or default_emulator(system)
            found = mame_program(emulator, system)
            if found is None:
                continue
            g = add(found, emulator, wheel)
            on = g["games"].setdefault(game.lower(), (game, []))[1]
            if wheel not in on:
                on.append(wheel)
    return out


def check_mame_driving_keys(config: Config) -> Check:
    """MAME driving games whose pedals no key presses, or that give one key two jobs.

    A game set up for a steering wheel can keep only the wheel's axis for a
    pedal in its own cfg, so on a keyboard panel it steers and accelerates
    but never brakes; the same cfgs can put two inputs on one key.  For the
    games the Main Menu's visible wheels launch with MAME, whose cfg names a
    pedal (see :mod:`spindoctor.mame_pedals`):

    * A pedal whose own key is gone while the folder-wide one has a key, or
      that names only a device MAME no longer finds: WARN.
    * One key alone on two inputs of different types, among what the game's
      cfg sets: WARN.
    * A folder-wide pedal with no key: INFO (real pedals work that way), or
      a WARN when it names only a lost device.

    Keys a driver gives its own inputs never appear in a cfg, so they aren't
    covered.  A wheel's own ``-cfg_directory`` / ``-ctrlr`` (RocketLauncher's
    MAME module parameters) are followed, as in the Coin/Start check.
    Diagnosis only.
    """
    from .mame_pedals import MamePedalKeys, _pedal_order, input_name

    name = "MAME driving keys"
    if not config.rocketlauncher_dir:
        return Check(name=name, status=Status.INFO,
                     detail="rocketlauncher_dir not configured; skipping")
    groups = _mame_wheel_games(config)
    if not groups:
        return Check(name=name, status=Status.INFO,
                     detail="no MAME games on the Main Menu's wheels")

    parent = Check(name=name, status=Status.OK)
    checked, with_pedals, bad = 0, 0, 0
    for (folder, _exe, own), g in groups.items():
        reader = MamePedalKeys(folder, g["exe"], own)
        checked += len(g["games"])
        games = [r for r in (reader.game(game) for game, _ in g["games"].values()) if r is not None]
        if not games:
            continue
        wheels: list[str] = []
        for r in games:
            wheels.extend(w for w in g["games"][r.game.lower()][1] if w not in wheels)
        with_pedals += len(games)
        node = Check(name=" / ".join(g["emulators"]) + (f" ({own})" if own else ""), status=Status.OK)
        n_games = f"{len(games)} game{'s' if len(games) != 1 else ''}"

        no_key = sorted((r for r in games if r.no_key),
                        key=lambda r: (not any(b.lost for _, b in r.no_key), r.game.lower()))
        doubled = sorted((r for r in games if r.two_jobs), key=lambda r: r.game.lower())
        bad += len({r.game.lower() for r in no_key + doubled})
        if no_key:
            listed = ", ".join(r.no_key_text() for r in no_key[:5])
            more = f", and {len(no_key) - 5} more" if len(no_key) > 5 else ""
            node.children.append(Check(
                name="pedals", status=Status.WARN,
                detail=(f"{len(no_key)} of {n_games} with pedals have a pedal that no key presses "
                        f"(Pedal 1 is usually the gas, Pedal 2 the brake): {listed}{more}"),
                fix=reader.pedal_fix(),
            ))
        if doubled:
            listed = ", ".join(r.two_jobs_text() for r in doubled[:5])
            more = f", and {len(doubled) - 5} more" if len(doubled) > 5 else ""
            node.children.append(Check(
                name="keys", status=Status.WARN,
                detail=(f"{len(doubled)} of {n_games} with pedals give one key two jobs, so one "
                        f"press does both: {listed}{more}"),
                fix=reader.two_jobs_fix(),
            ))
        for kind in sorted({k for r in games for k in r.as_folder}, key=_pedal_order):
            wide = reader.folder_binding(kind)
            if wide.has_key:
                continue
            affected = sum(1 for r in games if kind in r.as_folder)
            n_affected = f"{affected} game{'s' if affected != 1 else ''}"
            where = wide.source or "MAME's own keys"
            if wide.lost:
                node.children.append(Check(
                    name=where, status=Status.WARN,
                    detail=(f"{input_name(kind)} is bound to a device MAME no longer finds "
                            f"({wide.seq}), so {n_affected} with that pedal can't press it"),
                    fix=f"with MAME closed, bind {input_name(kind)} Inc again in {where}, or in "
                        "MAME's menu (Tab > Input (general))",
                ))
            else:
                how = wide.seq if wide.why() == "nothing" else f"{wide.why()}: {wide.seq}"
                node.children.append(Check(
                    name=where, status=Status.INFO,
                    detail=(f"{input_name(kind)} has no key ({how}): "
                            "fine for real pedals, but a keyboard panel can't press it in "
                            f"{n_affected}, unless a game's driver gives it a key of its own"),
                ))
        if node.children:
            node.detail = f"{n_games} with pedals on {', '.join(wheels)}"
            node.status = _worst(c.status for c in node.children)
            parent.children.append(node)

    games_text = f"MAME game{'s' if with_pedals != 1 else ''} with pedals"
    if not with_pedals:
        parent.detail = f"{checked} MAME game{'s' if checked != 1 else ''}: none whose cfg sets a pedal"
    elif bad:
        parent.detail = (f"{bad} of {with_pedals} MAME games with pedals have a pedal no key "
                         "presses, or a key with two jobs")
    elif any(c.status == Status.WARN for c in parent.children):
        parent.detail = (f"{with_pedals} {games_text}; a folder-wide pedal is bound to a device "
                         "MAME no longer finds")
    elif parent.children:
        parent.detail = (f"{with_pedals} {games_text}; some folder-wide pedals have no key "
                         "(fine for real pedals)")
    else:
        parent.detail = (f"{with_pedals} {games_text}: every pedal has a key and no key does "
                         "two jobs, as far as their cfgs show")
    parent.status = _worst(c.status for c in parent.children)
    return parent


# ─── RetroArch cores and hotkeys ─────────────────────────────────────────────
#
# RocketLauncher's RetroArch module gives each game a core and a config
# (spindoctor.retroarch).  A core that isn't in the cores folder stops every
# game that gets it; a config from an older RetroArch leaves the hotkeys added
# since on RetroArch's factory keys, letters a keyboard encoder sends.

_RETROARCH_MOVE_DOCS = "docs/cabinet-architecture-reference.md#moving-retroarch-wheels-to-a-current-retroarch"


@dataclass
class _RaCoreGap:
    """Games on one wheel that get a core whose DLL isn't there."""
    wheel: str
    system: str              # the system the module reads (a Games.ini System= can borrow one)
    system_id: str           # the module's ID for it, as in its error message
    core: str
    cores_dir: Path
    module: Path
    ini: Optional[Path]      # the module INI that sets LibRetro_Core; None: the module's default
    own: bool                # set under each game's own section, not the system's
    fallback: str            # the core these games would get without their own sections
    default: str             # the module's default core for the system
    games: list[str] = field(default_factory=list)
    sections: list[str] = field(default_factory=list)  # where LibRetro_Core is set, per game


@dataclass
class _RaConfig:
    """One config RocketLauncher's RetroArch module starts RetroArch with."""
    path: Path
    exists: bool
    program: Path
    wheels: list[str] = field(default_factory=list)
    shown: bool = False      # a wheel shown on the Main Menu uses it


def check_retroarch_cores_hotkeys(config: Config) -> Check:
    """RetroArch cores that aren't installed, and configs that leave hotkeys on factory keys.

    For every Main Menu wheel, each game RocketLauncher starts through a
    RetroArch module (``RetroArch.ahk`` 2.x, or a copy under another name) is
    given the core and the config the module gives it (see
    :mod:`spindoctor.retroarch`):

    * The core's ``cores\\<core>.dll`` isn't in the folder ``Emu_Path``
      names: WARN.  The module stops each such game ("dll is set to <core>
      but could not locate this file").  The node names the games, where
      ``LibRetro_Core`` is set and the closest installed core.
    * The config has no line for a hotkey the running RetroArch has (read
      from its program) whose factory key a panel sends: a letter or digit,
      or another key ``LEDBlinkyInputMap.xml`` or the config's own player
      binds use.  RetroArch gives the hotkey that key, so a panel button
      also slows the game down, rewinds or resets it: WARN, unless the
      config makes hotkeys wait for a held key (``input_enable_hotkey``).
      No config at all is the same: RetroArch starts with every factory key.

    Games RocketLauncher can't find are left to the ROM paths check.  Hidden
    wheels are capped at INFO.  A config RetroArch has already saved over
    holds the factory keys as lines of its own, which can't be told from keys
    set on purpose, so those aren't flagged.  Diagnosis only.
    """
    from .ledblinky_profiles import INPUT_MAP_NAME, key_from_retroarch, load_panel
    from .retroarch import (
        closest_core,
        hotkey_enable,
        key_text,
        known_hotkeys,
        module_systems,
        player_keys,
        read_cfg,
        unset_hotkeys,
    )
    from .rocketlauncher import SKIP_GENERATE_CONFIG

    name = "RetroArch cores and hotkeys"
    if not config.hyperspin_dir or not Path(config.hyperspin_dir).is_dir():
        return Check(name=name, status=Status.INFO, detail="hyperspin_dir not configured; skipping")
    if not config.rocketlauncher_dir:
        return Check(name=name, status=Status.INFO, detail="rocketlauncher_dir not configured; skipping")

    mm_path = Path(config.hyperspin_dir) / "Databases" / "Main Menu" / "Main Menu.xml"
    look = _RomLookup(Path(config.rocketlauncher_dir))
    hidden = _hidden_main_menu_wheels(mm_path)
    tables: dict[str, Optional[dict[str, tuple[str, str, str]]]] = {}
    gaps: dict[tuple[str, str, str, str, str], _RaCoreGap] = {}
    configs: dict[str, _RaConfig] = {}
    ra_games: dict[str, int] = {}  # wheel -> its games the RetroArch module starts

    def child(folder: Path, file: str) -> Optional[Path]:
        """*folder*\\*file*, found ignoring case; None when it isn't there."""
        lst = look.listing(folder)
        real = lst[0].get(file.lower()) if lst is not None else None
        return folder / real if real is not None else None

    # A game module (Modules\Game Modules\<game>\<game>.ahk) replaces the
    # emulator's; every other game of a source gets the same module and
    # program, so those are worked out once per source.
    listed = look.listing(look.modules_dir() / "Game Modules")
    game_modules = listed[1] if listed is not None else {}
    per_source: dict[int, tuple[Optional[Path], Optional[Path]]] = {}
    inis: dict[str, dict[str, dict[str, str]]] = {}
    folders: dict[tuple[str, str], str] = {}

    for system in _main_menu_wheels(mm_path):
        if system in SKIP_GENERATE_CONFIG:
            continue
        games, raw = _wheel_games(system, config.databases_dir)
        overrides = look.game_overrides(system)
        for game in games:
            src, _other = look.game_source(system, game, overrides)
            if src is None or src.stops or not src.emu_path:
                continue
            rl_name = raw.get(game, game)  # RL gets the XML name exactly as written
            if id(src) not in per_source:
                per_source[id(src)] = (look.module_file(src), _resolve_rom_path(src.emu_path, look.rl_dir))
            module, program = per_source[id(src)]
            if rl_name.lower() in game_modules:
                module = look.module_file(src, rl_name)
            if module is None:
                continue
            mkey = os.path.normcase(str(module))
            if mkey not in tables:
                tables[mkey] = module_systems(module) if look.exists(module) else None
            table = tables[mkey]
            # None: not a RetroArch module, or it stops at "not one of the known supported systems".
            entry = table.get(src.system.lower()) if table is not None else None
            if entry is None:
                continue
            if program is None or not look.exists(program):
                continue  # "emulator not found": the ROM paths check says so
            picked = look.pick(src, rl_name) if src.checkable() else None
            if picked is None and src.checkable() and not look.skips_rom_check(src.system):
                continue  # "Cannot find Rom": the ROM paths check says so
            rom_name = picked.rom_name if picked is not None else rl_name
            ra_games[system] = ra_games.get(system, 0) + 1

            # The core: LibRetro_Core under [<romName>], then [<System>], else the module's default.
            sections = [rom_name, src.system]
            core, ini = look.module_setting(module, src.system, rl_name, sections, "LibRetro_Core")
            core, section = core.strip(), ""
            if core and ini is not None:
                # In the file the value came from, [<romName>] is read first.
                ikey = os.path.normcase(str(ini))
                if ikey not in inis:
                    inis[ikey] = _read_rl_ini(ini)
                own = inis[ikey].get(rom_name.lower(), {}).get("libretro_core", "").strip()
                section = rom_name if own else src.system
            else:
                core, ini = entry[2], None
            cores_dir = program.parent / "cores"
            if child(cores_dir, f"{core}.dll") is None:
                own = section == rom_name
                key = (system.lower(), src.system.lower(), core.lower(), os.path.normcase(str(cores_dir)),
                       str(ini), str(own))
                if key not in gaps:
                    # Games with sections of their own would otherwise get the wheel's core.
                    fallback = (look.module_setting(module, src.system, rl_name, [src.system], "LibRetro_Core")[0]
                                .strip() or entry[2]) if own else ""
                    gaps[key] = _RaCoreGap(system, src.system, entry[1], core, cores_dir, module, ini, own,
                                           fallback, entry[2])
                gaps[key].games.append(game)
                gaps[key].sections.append(section)
                continue  # the module stops before RetroArch starts

            # The config: <ConfigFolder>\<System>.cfg, else <ConfigFolder>\<core>.cfg, else retroarch.cfg.
            # ConfigFolder is the same for every game without a module INI of its own.
            per_game = look.listing(module.parent / src.system)
            has_own = per_game is not None and f"{rl_name.lower()}.ini" in per_game[0]
            fkey = (mkey, src.system.lower())
            if has_own or fkey not in folders:
                folder = look.module_setting(module, src.system, rl_name, ["Settings"], "ConfigFolder")[0].strip()
                if not has_own:
                    folders[fkey] = folder
            else:
                folder = folders[fkey]
            cfg_dir = _resolve_rom_path(folder, look.rl_dir) if folder else program.parent / "config"
            if cfg_dir is None or not look.exists(cfg_dir):
                continue  # the module stops: "make sure ConfigFolder is pointing to your RetroArch config folder"
            sgb = look.module_setting(module, src.system, rl_name, sections, "SuperGameBoy")[0].strip()
            retro_system = ("Nintendo Super Game Boy" if entry[1].lower() == "libretro_sgb" or sgb.lower() == "true"
                            else entry[0])
            path = (child(cfg_dir, f"{retro_system}.cfg") or child(cfg_dir, f"{core}.cfg")
                    or child(program.parent, "retroarch.cfg"))
            used = configs.setdefault(
                os.path.normcase(str(path or program.parent / "retroarch.cfg")) + "|" + os.path.normcase(str(program)),
                _RaConfig(path or program.parent / "retroarch.cfg", path is not None, program))
            if system not in used.wheels:
                used.wheels.append(system)
            used.shown = used.shown or system not in hidden

    if not ra_games:
        return Check(name=name, status=Status.INFO,
                     detail="no Main Menu wheel starts games through RocketLauncher's RetroArch module")

    parent = Check(name=name, status=Status.OK)
    for gap in gaps.values():
        lst = look.listing(gap.cores_dir)
        installed = sorted((f[:-4] for f in (lst[0].values() if lst is not None else ())
                            if f.lower().endswith(".dll")), key=str.lower)
        # A module copy for a mixed wheel (hacks of several systems) has no real
        # default core; its games' cores say nothing about each other's.
        mixed = not gap.default.lower().endswith("_libretro")
        best, why = closest_core(gap.core, installed, [] if mixed else [
            (gap.fallback, "what the wheel's other games get"),
            (gap.default, f"the module's default for {gap.system}"),
        ])
        n = len(gap.games)
        who = (f"all {n} games get" if n > 1 and n == ra_games.get(gap.wheel)
               else f"{n} game{'s' if n != 1 else ''} ({_some(gap.games)}) {'get' if n != 1 else 'gets'}")
        under = (f"[{gap.sections[0]}]" if len(set(gap.sections)) == 1
                 else "each game's own section" if gap.own else f"[{gap.system}]")
        where = (f"LibRetro_Core under {under} in {gap.ini}" if gap.ini is not None
                 else f"the module's default for {gap.system}")
        have = (f"; closest installed core: {best} ({why})" if best
                else "" if installed else f"; {gap.cores_dir} holds no cores at all")
        pick = best or "<an installed core>"
        if gap.ini is not None:
            fix = (f"Set LibRetro_Core={pick} under {'their sections' if under.startswith('each') else under} "
                   f"in {gap.ini}, or put {gap.core}.dll in {gap.cores_dir}")
        else:
            fix = (f"Put {gap.core}.dll in {gap.cores_dir}, or set LibRetro_Core={pick} under [{gap.system}] "
                   f"in {gap.module.parent / (gap.module.stem + '.ini')}")
        node = Check(
            name=f"{gap.wheel}: {gap.core}", status=Status.WARN,
            detail=(f"{who} {gap.core} ({where}), which isn't in {gap.cores_dir}: RocketLauncher's RetroArch "
                    f"module stops {'it' if n == 1 else 'each one'} (\"Your {gap.system_id} dll is set to "
                    f"{gap.core} but could not locate this file\"){have}"),
            fix=fix)
        if gap.wheel in hidden:
            node.name += " (hidden on the Main Menu)"
            _cap_at_info(node)
        parent.children.append(node)

    panel: dict[str, str] = {}
    if config.ledblinky_dir and (Path(config.ledblinky_dir) / INPUT_MAP_NAME).is_file():
        try:
            panel = load_panel(Path(config.ledblinky_dir))
        except OSError:
            panel = {}
    knowns: dict[str, Optional[frozenset[str]]] = {}
    flagged = unchecked = 0
    for used in configs.values():
        pkey = os.path.normcase(str(used.program))
        if pkey not in knowns:
            knowns[pkey] = known_hotkeys(used.program)
            if knowns[pkey] is None:
                parent.children.append(Check(
                    name=str(used.program), status=Status.INFO,
                    detail="no hotkey names found in it, so which hotkeys it has can't be told; "
                           "its configs weren't checked"))
        known = knowns[pkey]
        if known is None:
            unchecked += 1
            continue
        cfg = read_cfg(used.path) if used.exists else {}
        if hotkey_enable(cfg):
            continue
        players = player_keys(cfg)
        items, lines = [], []
        for setting, key, what in unset_hotkeys(cfg, known):
            # A panel key: a letter or digit (a keyboard encoder sends those, its
            # sticks too), or a key the input map or the config's player binds use.
            label = panel.get(key_from_retroarch(key) or "") or players.get(key, "")
            if label or (len(key) == 1 and key.isalnum()):
                items.append(f"{what} on {key_text(key)}" + (f" ({label})" if label else ""))
                lines.append(f'input_{setting} = "nul"')
        if not items:
            continue
        wheels = f"used by {_some(used.wheels)}"
        if used.exists:
            count = (f"{len(items)} hotkeys have no line, so RetroArch gives each" if len(items) != 1
                     else "1 hotkey has no line, so RetroArch gives it")
            detail = f"{count} its factory key: {_some(items, 4)}; {wheels}"
            fix = (f"With RetroArch closed, add {_some(lines, 6)} to it (\"nul\" turns a hotkey off), or build "
                   f"it from a config the running RetroArch wrote: {_RETROARCH_MOVE_DOCS}")
        else:
            detail = ("isn't there, and neither is a <System>.cfg or <core>.cfg in the module's config folder, "
                      f"so RetroArch starts with its factory keys, among them {_some(items, 4)}; {wheels}")
            fix = ("Build a config\\<System>.cfg for these wheels from a config the running RetroArch wrote, "
                   f"with the panel's keys and the hotkeys you don't use set to \"nul\": {_RETROARCH_MOVE_DOCS}")
        flagged += 1
        parent.children.append(Check(name=str(used.path), status=Status.WARN if used.shown else Status.INFO,
                                     detail=detail, fix=fix))

    found = []
    if gaps:
        n_games = sum(len(g.games) for g in gaps.values())
        n_gap_wheels = len({g.wheel for g in gaps.values()})
        found.append(f"{n_games} game{'s' if n_games != 1 else ''} on {n_gap_wheels} "
                     f"wheel{'s' if n_gap_wheels != 1 else ''} {'get' if n_games != 1 else 'gets'} a core "
                     "that isn't installed")
    if flagged:
        found.append(f"{flagged} config{'s leave' if flagged != 1 else ' leaves'} hotkeys on factory keys "
                     "a panel sends")
    parent.status = _worst(c.status for c in parent.children)
    if found:
        parent.detail = "; ".join(found) + ("" if parent.status == Status.WARN
                                            else " (only on wheels hidden on the Main Menu)")
    else:
        n_wheels, checked = len(ra_games), len(configs) - unchecked
        parent.detail = f"{n_wheels} RetroArch wheel{'s' if n_wheels != 1 else ''}: every core is installed"
        if checked:
            parent.detail += (f", and {checked} config{'s leave' if checked != 1 else ' leaves'} no hotkey on a "
                              "factory key a panel sends")
        if unchecked:
            parent.detail += f"; {unchecked} config{'s' if unchecked != 1 else ''} not checked"
    return parent


@dataclass(frozen=True)
class _EmuFolderSetting:
    """One emulator config value that names a ROM or save folder.

    ``key`` is a regex matched against the whole lower-cased key name;
    ``section``, ``count_key`` and ``module_writes`` are lower-case too.
    """
    emulator: str                 # display name
    exes: tuple[str, ...]         # Emu_Path exe names that identify the emulator
    filename: str                 # config file in the emulator's folder
    key: str
    section: str = ""             # only this [section]; "" = any
    count_key: str = ""           # numbered keys at or above this key's value are unused
    file_value: bool = False      # the value names a file; check its folder
    rl_module: str = ""           # file lives in RocketLauncher\Modules\<rl_module>\ instead
    module_writes: str = ""       # a module that writes this key sets the folder at launch
    off_when: tuple[str, str] = ("", "")  # (key, value) under which the setting is unused


# Emulators that keep their own ROM / save folder, which neither
# generate-config nor migrate rewrites.  Add a row to cover another one.
# MAME's mame.ini ``rompath`` is left out on purpose: RocketLauncher passes
# -rompath on the command line, so a stale value there is cosmetic.
# ``module_writes`` spots the same case in a module that writes the setting
# before each launch: the stock AAE module (mame_rom_path) and the Demul
# v0.5.8 / v0.7 modules (they append the ROM folder and bump romsPathsCount).
# The Demul v0.5.6 / v0.5.7 modules only pass -rom=, so Demul searches roms0..N.
_EMU_FOLDER_SETTINGS = (
    _EmuFolderSetting("AAE", ("aae.exe",), "aae.ini", r"mame_rom_path",
                      module_writes="mame_rom_path"),
    _EmuFolderSetting("Demul", ("demul.exe",), "Demul.ini", r"roms\d+",
                      section="files", count_key="romspathscount",
                      module_writes="romspathscount"),
    # eepromfile is the one shared save file only while eepromshare is on (the
    # default).  With it off PokeMini saves next to each ROM and just writes the
    # last game's .eep back here, so a stale value breaks nothing.
    _EmuFolderSetting("PokeMini", ("pokemini.exe",), "pokemini.cfg", r"eepromfile",
                      file_value=True, off_when=("eepromshare", "no")),
    _EmuFolderSetting("Daphne", (), "Daphne.ini", r"homedir", rl_module="Daphne"),
)

# Global Emulators.ini keys that hold the emulator exe (as _read_emulator_exe).
_EMU_PATH_KEYS = ("emu_path", "emulator_application_path", "emulator_path")


def _read_ini_entries(path: Path) -> list[tuple[str, str, str]]:
    """``(section, key, value)`` for every ``key=value`` line of *path*.

    Loose on purpose: emulator configs repeat a section (Demul writes a second
    ``[main]``) or have no section at all (pokemini.cfg), which configparser
    rejects.  Names keep their case; callers compare them lower-cased.
    """
    import re

    text = _read_windows_text(path)
    entries: list[tuple[str, str, str]] = []
    section = ""
    for line in text.splitlines():
        s = line.strip()
        if not s or s[0] in ";#":
            continue
        if s[0] == "[" and s[-1] == "]":
            section = s[1:-1].strip()
        elif "=" in s:
            key, value = s.split("=", 1)
            # aae.ini puts comments after values: "doublebuffer = 1 ;Enable ..."
            value = re.sub(r"\s+;.*$", "", value)
            entries.append((section, key.strip(), value.strip()))
    return entries


def _dir_exists(p: Path) -> bool:
    try:
        return p.is_dir()
    except (OSError, ValueError):
        return False


def _subfolders(folder: Path) -> list[Path]:
    try:
        with os.scandir(folder) as it:
            return sorted((Path(e.path) for e in it if e.is_dir()), key=lambda p: p.name.lower())
    except OSError:
        return []


def _setting_folder(value: str, base: Optional[Path], file_value: bool) -> Optional[Path]:
    """The folder a config value points at, or None when it can't be checked.

    A relative value resolves from *base* (the emulator's folder, where
    RocketLauncher starts it); with no base it is skipped.  An absolute Windows
    drive path can only be checked on Windows (as ``_resolve_emu_path``).
    """
    from pathlib import PureWindowsPath

    pw = PureWindowsPath(value)
    if pw.drive:
        if os.name != "nt":
            return None
        p = Path(value)
    elif Path(value).is_absolute():
        p = Path(value)
    elif base is not None:
        p = Path(os.path.normpath(base.joinpath(*pw.parts)))
    else:
        return None
    return p.parent if file_value else p


def _rebased_setting(value: str, folder: Path, roms_dir: str, file_value: bool) -> Optional[str]:
    """*value* moved under *roms_dir* when the same trailing folders exist there
    (``J:\\Games\\Sega Naomi`` → ``<roms_dir>\\Sega Naomi``), longest tail first."""
    if not roms_dir:
        return None
    from pathlib import PureWindowsPath

    parts = folder.parts[1:] if folder.anchor else folder.parts
    for i in range(len(parts)):
        candidate = Path(roms_dir).joinpath(*parts[i:])
        if _dir_exists(candidate):
            if file_value:
                return str(candidate / PureWindowsPath(value).name)
            return str(candidate) + (os.sep if value.endswith(("\\", "/")) else "")
    return None


def _module_writes(module: Path, key: str, cache: dict) -> bool:
    """Whether RocketLauncher *module* writes *key* (lower-case) into the
    emulator's config before launch: a ``Write`` line naming it, outside a
    ``;`` comment."""
    if (module, key) not in cache:
        try:
            text = module.read_text(encoding="utf-8", errors="replace").lower()
        except OSError:
            text = ""
        cache[(module, key)] = any(
            "write" in code and key in code
            for code in (line.split(";", 1)[0] for line in text.splitlines())
        )
    return cache[(module, key)]


def _emulator_config_files(
    config: Config,
) -> list[tuple[_EmuFolderSetting, Path, Optional[Path], Optional[Path]]]:
    """``(setting, config file, emulator folder, managing module)`` for each
    installed emulator in ``_EMU_FOLDER_SETTINGS``.

    Emulator folders come from the ``Emu_Path`` entries of Global Emulators.ini.
    An emulator with no usable entry there is looked for one level under
    ``emulators_dir`` instead.  A RocketLauncher module INI has no emulator
    folder (None).  The managing module is set only when every entry that
    launches the folder uses a module that writes the setting itself.
    """
    from pathlib import PureWindowsPath

    rl_dir = Path(config.rocketlauncher_dir) if config.rocketlauncher_dir else None
    known_exes = {exe for s in _EMU_FOLDER_SETTINGS for exe in s.exes}

    # (exe, candidate folders, module file) per known emulator in Global Emulators.ini.
    emus: list[tuple[str, list[Path], Path]] = []
    global_ini = rl_dir / "Settings" / "Global Emulators.ini" if rl_dir else None
    if global_ini is not None and global_ini.is_file():
        try:
            entries = _read_ini_entries(global_ini)
        except OSError:  # locked / unreadable: fall back to emulators_dir
            entries = []
        sections: dict[str, tuple[str, dict[str, str]]] = {}
        for section, key, value in entries:
            sections.setdefault(section.lower(), (section, {}))[1].setdefault(key.lower(), value)
        for section, keys in sections.values():
            emu_path = next((keys[k] for k in _EMU_PATH_KEYS if keys.get(k)), "")
            exe = PureWindowsPath(emu_path).name.lower()
            if exe not in known_exes:
                continue
            # RocketLauncher resolves Module= from Modules\<emulator>\ (default <emulator>.ahk).
            module = PureWindowsPath(keys.get("module") or f"{section}.ahk")
            emus.append((
                exe,
                [c.parent for c in _resolve_emu_path(emu_path, rl_dir)],
                Path(os.path.normpath(rl_dir.joinpath("Modules", section, *module.parts))),
            ))

    subdirs: Optional[list[Path]] = None
    writes_cache: dict = {}
    found: list[tuple[_EmuFolderSetting, Path, Optional[Path], Optional[Path]]] = []
    for setting in _EMU_FOLDER_SETTINGS:
        if setting.rl_module:
            module_ini = rl_dir / "Modules" / setting.rl_module / setting.filename if rl_dir else None
            if module_ini is not None and module_ini.is_file():
                found.append((setting, module_ini, None, None))
            continue
        # folder -> modules of the entries that launch it (several can share one)
        folders: dict[Path, list[Path]] = {}
        for exe, dirs, module in emus:
            if exe in setting.exes:
                hit = next((d for d in dirs if (d / setting.filename).is_file()), None)
                if hit is not None:
                    folders.setdefault(hit, []).append(module)
        if not folders and config.emulators_dir:
            if subdirs is None:
                subdirs = _subfolders(Path(config.emulators_dir))
            folders = {d: [] for d in subdirs if (d / setting.filename).is_file()}
        for folder, modules in folders.items():
            managed = None
            if setting.module_writes and modules and all(
                    _module_writes(m, setting.module_writes, writes_cache) for m in modules):
                managed = modules[0]
            found.append((setting, folder / setting.filename, folder, managed))
    return found


def check_emulator_rom_paths(config: Config) -> Check:
    """Flag ROM / save folders that emulators keep in their *own* config files.

    After a ROM-drive move, ``generate-config`` rewrites RocketLauncher's
    ``Rom_Path`` values, but some emulators read ROMs or saves from a folder in
    their own config: AAE's ``mame_rom_path``, Demul's ``roms0..N`` (the v0.5.7
    module only passes ``-rom=``), PokeMini's ``eepromfile`` and the Daphne
    module's per-game ``homedir``.  Neither ``generate-config`` nor ``migrate``
    rewrites those, so the games can't find their ROMs while every
    RocketLauncher check passes.

    Diagnosis only: each missing folder is a WARN naming the file, key and
    current value, plus the exact replacement when the same folder exists under
    ``roms_dir``.  It is only INFO when the emulator's RocketLauncher module
    writes that setting itself before every launch.
    """
    import re

    name = "Emulator ROM folders"
    configs = _emulator_config_files(config)
    if not configs:
        labels = [s.emulator for s in _EMU_FOLDER_SETTINGS]
        return Check(
            name=name, status=Status.INFO,
            detail=f"no {', '.join(labels[:-1])} or {labels[-1]} config found",
        )

    parent = Check(name=name, status=Status.OK)
    for setting, path, base, managed in configs:
        node = Check(name=f"{setting.emulator}: {path}", status=Status.OK)
        try:
            entries = [(k, v) for sec, k, v in _read_ini_entries(path)
                       if not setting.section or sec.lower() == setting.section]
        except OSError as e:
            node.status = Status.INFO
            node.detail = f"unreadable: {e}"
            parent.children.append(node)
            continue

        off_key, off_value = setting.off_when
        if off_key and any(
            k.lower() == off_key and v.strip('"').strip().lower() in (off_value, "false", "0")
            for k, v in entries
        ):
            node.detail = f"{off_key}={off_value}, so {setting.key} isn't used"
            parent.children.append(node)
            continue

        limit = None
        if setting.count_key:
            counts = [v for k, v in entries if k.lower() == setting.count_key]
            if counts and counts[-1].isdigit():
                limit = int(counts[-1])

        # (key, value) -> number of entries, so 17 Daphne games sharing one
        # stale homedir make one row.
        missing: dict[tuple[str, str], int] = {}
        checked = 0
        for key, value in entries:
            value = value.strip('"').strip()
            if not value or not re.fullmatch(setting.key, key.lower()):
                continue
            number = re.search(r"\d+$", key)
            if limit is not None and number and int(number.group()) >= limit:
                continue
            folder = _setting_folder(value, base, setting.file_value)
            if folder is None:
                continue
            checked += 1
            if not _dir_exists(folder):
                missing[(key, value)] = missing.get((key, value), 0) + 1

        if missing and managed is not None:
            # The module sets the folder before every launch: harmless leftovers.
            keys = ", ".join(dict.fromkeys(k for k, _ in missing))
            node.status = Status.INFO
            node.detail = f"{keys} not found; harmless, {managed.name} sets the folder at launch"
            parent.children.append(node)
            continue
        for (key, value), count in missing.items():
            folder = _setting_folder(value, base, setting.file_value)
            new = _rebased_setting(value, folder, config.roms_dir, setting.file_value)
            node.children.append(Check(
                name=key, status=Status.WARN,
                detail=f"folder not found: {value}" + (f" ({count} entries)" if count > 1 else ""),
                fix=(f"In {path}, set {key}={new}" if new
                     else f"In {path}, point {key} at the folder's new location"),
            ))
        if node.children:
            node.status = Status.WARN
            node.detail = f"{sum(missing.values())} of {checked} folder path(s) not found"
        elif checked:
            node.detail = f"{checked} folder path(s) OK"
        else:
            node.detail = "no checkable folder paths (unset or relative)"
        parent.children.append(node)

    parent.status = _worst(c.status for c in parent.children)
    return parent


def _rl_emulator_entries(config: Config) -> list[tuple[str, str, list[Path]]]:
    """``(emulator name, exe name lower-cased, candidate exe paths)`` per emulator.

    From ``Global Emulators.ini`` and each system's own
    ``Settings\\<System>\\Emulators.ini`` (their ``[ROMS]`` sections aside),
    with ``Emu_Path`` resolved as :func:`_resolve_emu_path` does.
    """
    from pathlib import PureWindowsPath

    if not config.rocketlauncher_dir:
        return []
    rl_dir = Path(config.rocketlauncher_dir)
    settings = rl_dir / "Settings"
    inis = [settings / "Global Emulators.ini"]
    inis += [d / "Emulators.ini" for d in _subfolders(settings)]
    out = []
    for ini in inis:
        try:
            entries = _read_ini_entries(ini) if ini.is_file() else []
        except OSError:
            continue
        sections: dict[str, tuple[str, dict[str, str]]] = {}
        for section, key, value in entries:
            if section.lower() != "roms":
                sections.setdefault(section.lower(), (section, {}))[1].setdefault(
                    key.lower(), value)
        for section, keys in sections.values():
            emu_path = next((keys[k] for k in _EMU_PATH_KEYS if keys.get(k)), "").strip('"')
            if emu_path:
                out.append((section, PureWindowsPath(emu_path).name.lower(),
                            _resolve_emu_path(emu_path, rl_dir)))
    return out


def _daphne_emulator_folders(config: Config) -> dict[Path, list[str]]:
    """Folder -> RocketLauncher emulator names, for each Daphne or Singe build.

    An emulator counts when its ``Emu_Path`` names ``daphne.exe`` or a
    ``dapinput.ini`` sits beside the exe (a renamed build).  Emulators come
    from ``Global Emulators.ini`` and from each system's own
    ``Settings\\<System>\\Emulators.ini``; when neither has one, from the
    folders one level under ``emulators_dir`` holding either file (no names).
    """
    from .daphne_keys import KEY_FILE

    found: dict[Path, list[str]] = {}
    for section, exe, candidates in _rl_emulator_entries(config):
        for candidate in candidates:
            folder = candidate.parent
            if ((exe == "daphne.exe" and candidate.is_file())
                    or (folder / KEY_FILE).is_file()):
                names = found.setdefault(folder, [])
                if section not in names:
                    names.append(section)
                break
    if not found and config.emulators_dir:
        for folder in _subfolders(Path(config.emulators_dir)):
            if (folder / KEY_FILE).is_file() or (folder / "daphne.exe").is_file():
                found[folder] = []
    return found


def _some(items: list[str], shown: int = 3) -> str:
    """The first *shown* items, then how many more."""
    more = f" and {len(items) - shown} more" if len(items) > shown else ""
    return ", ".join(items[:shown]) + more


def check_daphne_keys(config: Config) -> Check:
    """Daphne / Singe key files that leave an action on key 0.

    Daphne 1.0.x and its Singe builds (SDL 1.2) read a ``dapinput.ini`` line
    such as ``KEY_QUIT = 27 0 0`` as two keyboard keys and a joystick button.
    SDL 1.2 reports keys it has no name for (volume and media keys) as 0, and
    Daphne checks every action's two key slots, so a 0 slot isn't "no key":
    one Volume Up press can quit, pause or tilt the game.  Actions the file
    leaves out keep Daphne's built-in keys, most of which have a 0 slot too
    (see :mod:`spindoctor.daphne_keys`).

    Each emulator folder's ``dapinput.ini`` is read, plus the
    ``controls\\*.ini`` files RocketLauncher's Daphne module copies over it
    before every launch.  A file that leaves actions on key 0 is a WARN
    naming them (quit, pause, service and test first), with the lines to
    write: 296 (F15, a key nothing sends) in each 0 slot.  Diagnosis only.
    """
    from .daphne_keys import FILLER, KEY_FILE, label, read_key_file

    name = "Daphne keys"
    folders = _daphne_emulator_folders(config)
    if not folders:
        return Check(name=name, status=Status.INFO, detail="no Daphne or Singe emulator found")

    parent = Check(name=name, status=Status.OK)
    unreadable = 0
    for folder, emulators in folders.items():
        try:
            with os.scandir(folder / "controls") as it:
                controls = [Path(e.path) for e in it
                            if e.is_file() and e.name.lower().endswith(".ini")]
        except OSError:
            controls = []
        controls.sort(key=lambda p: (p.name.lower() != KEY_FILE, p.name.lower()))
        title = ", ".join(emulators) or folder.name
        for path in [folder / KEY_FILE] + controls:
            node = Check(name=f"{title}: {path}", status=Status.OK)
            parent.children.append(node)
            try:
                report = read_key_file(path)
            except OSError as e:
                unreadable += 1
                node.status = Status.INFO
                node.detail = f"unreadable: {e}"
                continue
            if not report.exists and controls:
                node.status = Status.INFO
                node.detail = ("not there yet; RocketLauncher's Daphne module copies one "
                               "from controls\\ before each launch")
                continue

            why = ""
            if not report.exists:
                why = f"no {KEY_FILE}, so Daphne uses its built-in keys"
            elif not report.header and report.bom:
                why = ("the file starts with a byte-order mark, so Daphne never finds "
                       "its [KEYBOARD] line and uses its built-in keys")
            elif not report.header:
                why = "no [KEYBOARD] line, so Daphne uses its built-in keys"
            elif report.stopped:
                why = (f"Daphne stops reading at line {report.stopped_line} ({report.stopped}), "
                       "so the actions after it keep its built-in keys")

            zero = report.zero_slots()
            if not zero:
                node.status = Status.INFO if why else Status.OK
                node.detail = why or "no action left on key 0"
                continue
            names = [label(s.action) for s in zero]
            node.status = Status.WARN
            node.detail = (f"{_some(names, 5)} left on key 0: any key SDL 1.2 doesn't know, "
                           f"such as a volume or media key, presses {'it' if len(zero) == 1 else 'them'}")
            built_in = [s.fixed() for s in zero if not s.line]
            if why:
                node.detail = f"{why}; {node.detail}"
            elif built_in:
                node.detail += (f" ({len(built_in)} of them aren't in the file, so Daphne's "
                                "built-in keys apply)")
            if path == folder / KEY_FILE and controls:
                node.detail += ("; RocketLauncher's Daphne module copies controls\\<game>.ini "
                                "or controls\\dapinput.ini over this file before each launch, "
                                "so fix those too")
            if report.exists and not report.header and report.bom:
                node.fix = (f"With Daphne closed, save {path} as ANSI or UTF-8 without a "
                            "byte-order mark, then run doctor again")
                continue
            in_file = [s.fixed() for s in zero if s.line]
            fixes = []
            if in_file:
                fixes.append(f"set {_some(in_file)}")
            if report.stopped:
                # The lines after it may set the rest; doctor can tell once Daphne reads them.
                fixes.append(f"fix or remove line {report.stopped_line}, then run doctor again")
            elif built_in:
                fixes.append(f"add {_some(built_in)} before END" if report.exists
                             else f"create it with [KEYBOARD], {_some(built_in)}, then END")
            node.fix = (f"With Daphne closed, put {FILLER} (F15, a key nothing sends) in every "
                        f"0 key slot of {path}: " + "; ".join(fixes))

    total = len(parent.children) - unreadable
    warned = sum(1 for c in parent.children if c.status == Status.WARN)
    if warned:
        parent.detail = (f"{warned} of {total} key file{'s' if total != 1 else ''} "
                         f"{'leaves' if warned == 1 else 'leave'} actions on key 0, which a "
                         "volume or media key presses")
    else:
        parent.detail = f"{total} key file{'s' if total != 1 else ''}: no action left on key 0"
    if unreadable:
        parent.detail += f"; {unreadable} can't be read"
    parent.status = _worst(c.status for c in parent.children)
    return parent


# Layout items that draw an element's artwork (MAME layout version 2).
_LAYOUT_ART_ITEMS = ("backdrop", "overlay", "bezel", "cpanel", "marquee")


def _layout_views(lay: Path) -> "tuple[list[tuple[str, Optional[list[str]]]], str]":
    """The views of a MAME layout (``.lay``) file in file order, as ``(name,
    image files its artwork items draw)``, the files None when an item names
    an element the file doesn't define; and why MAME can't use the file
    ("" when it can)."""
    try:
        root = ET.fromstring(lay.read_bytes())
    except OSError as e:
        return [], f"can't be read ({e.strerror or e})"
    except ET.ParseError as e:
        return [], f"isn't valid XML ({e})"
    if root.tag != "mamelayout" or (root.get("version") or "").strip() != "2":
        return [], 'isn\'t a <mamelayout version="2"> layout'
    images = {
        (el.get("name") or ""): [img.get("file") or "" for img in el.iter("image") if img.get("file")]
        for el in root.findall("element")
    }
    views: list[tuple[str, Optional[list[str]]]] = []
    for view in root.findall("view"):
        files: Optional[list[str]] = []
        for item in view:
            if item.tag not in _LAYOUT_ART_ITEMS:
                continue
            ref = item.get("element") or ""
            if ref not in images:
                files = None
                break
            files += images[ref]
        views.append((view.get("name") or "", files))
    return views, ""


def _layout_view_shown(name: str, views: "list[tuple[str, Optional[list[str]]]]") -> str:
    """The view MAME shows for ``-view "<name>"``: the first whose name starts
    with *name*, ignoring case, else the first one ("" when there is none)."""
    low = name.lower()
    return next((v for v, _f in views if v.lower().startswith(low)), views[0][0] if views else "")


def _vectrex_artwork(look: _RomLookup, emu_dir: Path) -> "tuple[list[Check], str, bool]":
    """The findings on one MESS folder's Vectrex artwork for
    :func:`check_vectrex_overlays`: the rows, a detail for the wheel when no
    row warns, and False when there's no overlay of any kind."""
    import re
    from pathlib import PureWindowsPath

    def listing(folder: Optional[Path]) -> "tuple[dict[str, str], dict[str, str]]":
        found = look.listing(folder) if folder is not None else None
        return found if found is not None else ({}, {})

    # Each folder listed once, names looked up ignoring case, as Windows does.
    emu_dirs = listing(emu_dir)[1]
    art_dir = emu_dir / emu_dirs["artwork"] if "artwork" in emu_dirs else None
    art_files, art_dirs = listing(art_dir)
    vec_dir = art_dir / art_dirs["vectrex"] if art_dir is not None and "vectrex" in art_dirs else None
    vec_files = listing(vec_dir)[0]
    where = vec_dir or (art_dir or emu_dir / "artwork") / "Vectrex"  # as the module spells it
    lay = where / vec_files.get("vectrex.lay", "vectrex.lay")
    has_lay = "vectrex.lay" in vec_files

    def stems(files: "dict[str, str]", ext: str) -> "dict[str, str]":
        return {low[:-len(ext)]: real[:-len(ext)] for low, real in files.items()
                if low.endswith(ext) and len(low) > len(ext)}

    arts = sorted({**stems(art_files, ".art"), **stems(vec_files, ".art")}.values(), key=str.lower)
    pngs = stems(vec_files, ".png")
    if not arts and not pngs and not has_lay:
        return [], f"no overlays in {where}: every game shows plain white vectors", False

    views, error = _layout_views(lay) if has_lay else ([], "")
    if error:
        return [Check(
            name="vectrex.lay", status=Status.WARN,
            detail=f"{lay} {error}, so MESS ignores it and no game shows its overlay",
            fix=(f'Correct {lay}: valid XML in a <mamelayout version="2"> element (an & in a game\'s '
                 "name is written &amp;)"),
        )], "", True

    names = {v.lower() for v, _f in views}
    rows: list[Check] = []
    # Overlays still in the pre-0.107 .art format.  "Game (USA) (A00ED3D6)"
    # is one of two dumps' copies of the overlay of the game "Game (USA)".
    crc = re.compile(r"\s\([0-9a-f]{8}\)$", re.IGNORECASE)
    old = [a for a in arts if a.lower() not in names and crc.sub("", a).lower() not in names]
    if old:
        n = len(old)
        rows.append(Check(
            name="Old .art overlays", status=Status.WARN,
            detail=(f"{n} .art overlay{'s' if n != 1 else ''} with no view in "
                    f"{'vectrex.lay' if has_lay else 'a vectrex.lay (there is none)'} ({_some(old)}): "
                    "MAME and MESS stopped reading .art files in 0.107, so "
                    f"{'these games run' if n != 1 else 'this game runs'} without an overlay"),
            fix=(f"Give each game a view in {lay}, named exactly as its ROM, that draws the .art file's "
                 f"PNG saved as {where / '<game>.png'}"),
        ))

    # PNGs the module asks MESS for a view of, with no view of that name.
    lost = [real for low, real in sorted(pngs.items()) if low not in names]
    if lost and not has_lay:
        rows.append(Check(
            name="vectrex.lay", status=Status.WARN,
            detail=(f"not in {where}: the module asks MESS for the view of each of the {len(lost)} "
                    "games with an overlay PNG there, but MESS has only its own plain views"),
            fix=f"Add {lay} with one view per PNG, named exactly as the PNG, drawing it as an overlay",
        ))
    elif lost:
        n = len(lost)
        if views:
            got = [f"{p} gets {_layout_view_shown(p, views)}'s" for p in lost]
            why = f"the module asks MESS for that view, and MESS shows another one ({_some(got)})"
        else:
            why = f"vectrex.lay has no views, so they show plain white vectors ({_some(lost)})"
        rows.append(Check(
            name="Overlay PNGs", status=Status.WARN,
            detail=f"{n} overlay PNG{'s' if n != 1 else ''} with no view of the same name in vectrex.lay: {why}",
            fix=f'Add a <view name="<game>"> drawing <game>.png to {lay} for each, named exactly as the PNG',
        ))

    # Views the module asks for that MESS doesn't reach, or that draw nothing.
    late: list[str] = []
    broken: list[str] = []
    for i, (view, files) in enumerate(views):
        low = view.lower()
        if low not in pngs:
            continue
        first = next((v for v, _f in views[:i] if v.lower().startswith(low)), None)
        if first is not None:
            late.append(f"{view} gets {first}'s" if first.lower() != low else f"{view} (twice)")
        elif files is None or not all(look.exists(where.joinpath(*PureWindowsPath(f).parts)) for f in files):
            broken.append(view)
    if late:
        n = len(late)
        rows.append(Check(
            name="View order", status=Status.WARN,
            detail=(f"{n} game{'s get' if n != 1 else ' gets'} an earlier view whose name starts with "
                    f"{'theirs' if n != 1 else 'its own'} ({_some(late)}): MESS takes the first view whose "
                    "name starts with the one asked for"),
            fix=(f"In {lay}, put each game's view above every longer name it starts with (views sorted "
                 "by name are in that order), and keep one view per name"),
        ))
    if broken:
        n = len(broken)
        rows.append(Check(
            name="Overlay images", status=Status.WARN,
            detail=(f"{n} game{'s' if n != 1 else ''}' view draws an image that isn't in {where}, or an "
                    f"element vectrex.lay doesn't define ({_some(broken)}), so "
                    f"{'they show' if n != 1 else 'it shows'} no overlay"),
            fix=f"In {lay}, give each view's overlay an <element> whose <image file=\"...\"> is in {where}",
        ))

    # Views no game reaches: the module asks for -view standard without the PNG.
    unasked = [v for v, _f in views if v.lower() not in pngs]
    if unasked:
        n = len(unasked)
        rows.append(Check(
            name="Views without a PNG", status=Status.INFO,
            detail=(f"{n} view{'s' if n != 1 else ''} in vectrex.lay with no PNG of the same name "
                    f"({_some(unasked)}): the module starts a game with -view standard (plain white "
                    f"vectors) unless {where / '<game>.png'} is there"),
            fix=f"For each such game on the wheel, save its overlay as {where / '<view name>.png'}",
        ))

    good = sum(1 for low in pngs if low in names)
    detail = (f"{good} overlay{'s' if good != 1 else ''} in {where}, each with its own view in vectrex.lay"
              if good else f"no overlay PNG in {where}")
    if arts and not old:
        detail += (f"; {len(arts)} old .art file{'s are' if len(arts) != 1 else ' is'} unused "
                   "(MESS reads only vectrex.lay)")
    return rows, detail, True


def check_vectrex_overlays(config: Config) -> Check:
    """Vectrex games that start without their color overlay, or with another game's.

    A Vectrex draws white vectors; each game came with a colored plastic
    overlay.  RocketLauncher's MESS module starts a Vectrex game with
    ``-view "<romName>"`` when ``<emulator folder>\\artwork\\Vectrex\\<romName>.png``
    exists, else ``-view standard`` (plain white).  MESS reads the views from
    ``artwork\\vectrex\\vectrex.lay`` (a MAME layout file; MAME and MESS
    stopped reading ``.art`` files in 0.107) and takes the first view whose
    name starts with the name asked for, ignoring case; with none, the file's
    first view: another game's overlay.

    Per visible Main Menu wheel with "vectrex" in its name whose default
    emulator uses the MESS module, in the ``artwork`` folder beside its
    ``Emu_Path``:

    * ``.art`` overlays (in ``artwork`` or ``artwork\\Vectrex``) whose game has
      no view in ``vectrex.lay``: WARN, the game runs without its overlay.
    * PNGs with no view of the same name (or no ``vectrex.lay`` at all): WARN,
      MESS shows another view.
    * A game whose view comes after a view whose name starts with the game's
      ("Polar Rescue (USA) (Beta)" before "Polar Rescue (USA)"): WARN.
    * A game's view drawing an image that isn't there, or an element the
      file doesn't define: WARN.  A ``vectrex.lay`` MESS can't read: WARN.
    * Views with no PNG of their name (the module never asks for them), and
      ``Use_Overlays=false`` for the system in the module's INI: INFO.

    Diagnosis only.
    """
    name = "Vectrex overlays"
    if not config.hyperspin_dir or not Path(config.hyperspin_dir).is_dir():
        return Check(name=name, status=Status.INFO, detail="hyperspin_dir not configured; skipping")
    if not config.rocketlauncher_dir:
        return Check(name=name, status=Status.INFO, detail="rocketlauncher_dir not configured; skipping")

    mm_path = Path(config.hyperspin_dir) / "Databases" / "Main Menu" / "Main Menu.xml"
    hidden = _hidden_main_menu_wheels(mm_path)
    look = _RomLookup(Path(config.rocketlauncher_dir))
    folders: dict[str, tuple[list[Check], str, bool]] = {}  # one reading per MESS folder
    parent = Check(name=name, status=Status.OK)
    for system in _main_menu_wheels(mm_path):
        if "vectrex" not in system.lower() or system in hidden:
            continue
        src = look.source(system)
        module = look.module_file(src) if src is not None and src.emu_where else None
        if module is None or module.name.lower() != "mess.ahk":
            continue
        node = Check(name=system, status=Status.OK)
        parent.children.append(node)
        program = _resolve_rom_path(src.emu_path, look.rl_dir) if src.emu_path else None
        if program is None:
            node.status = Status.INFO
            node.detail = (f"no Emu_Path in {src.emu_where}" if not src.emu_path
                           else "Emu_Path uses a Windows drive letter; can't check it on this OS")
            continue
        emu_dir = _windows_case(program.parent)
        if not emu_dir.is_dir():
            node.status = Status.INFO
            node.detail = f"emulator folder not found: {emu_dir} (see ROM paths)"
            continue
        key = os.path.normcase(str(emu_dir))
        if key not in folders:
            folders[key] = _vectrex_artwork(look, emu_dir)
        rows, detail, found = folders[key]
        node.children = list(rows)
        # The module's own INI can switch overlays off for the whole system.
        ini = module.parent / f"{module.stem}.ini"
        if _read_rl_ini(ini).get(system.lower(), {}).get("use_overlays", "").strip().lower() == "false":
            node.children.append(Check(
                name="Use_Overlays", status=Status.INFO,
                detail=(f"Use_Overlays=false under [{system}] in {ini}: the module starts MESS with "
                        "-nouse_overlays, so no game shows its overlay"),
                fix=f"Set Use_Overlays=true under [{system}] in {ini}",
            ))
        node.status = _worst(c.status for c in node.children) if found else Status.INFO
        node.detail = detail if node.status != Status.WARN else f"MESS folder {emu_dir}"

    if not parent.children:
        return Check(name=name, status=Status.INFO,
                     detail="no visible Vectrex wheel starts with RocketLauncher's MESS module")
    total = len(parent.children)
    warned = sum(1 for c in parent.children if c.status == Status.WARN)
    plural = "s" if total != 1 else ""
    if warned:
        parent.detail = (f"{warned} of {total} Vectrex wheel{plural} on MESS start{'s' if warned == 1 else ''} "
                         "some games without their overlay, or with another game's")
    else:
        parent.detail = f"{total} Vectrex wheel{plural} on MESS: no overlay problem found"
    parent.status = _worst(c.status for c in parent.children)
    return parent


def check_led_coverage(config: Config) -> Check:
    """Report how many wheel games have LEDBlinky control/color entries.

    Purely informational, and deliberately **cache-only**: it never triggers a
    fresh ``mame -listxml`` (which can take minutes). Games are those in every
    wheel that uses MAME ROM names, plus their parents, the set ``ledblinky
    generate`` works on. Without a fresh cached listxml it still counts what
    SpinDoctor's LEDBlinky library can restore; with neither it points the
    user at ``ledblinky audit``.

    "Could be generated" games are the actionable bucket: no LEDBlinky entry
    yet, but the library or MAME's input data has one, so ``ledblinky
    generate`` can light them up. A child WARN flags live files holding
    thousands of entries for games in no wheel: LEDBlinky loads them all at
    startup before it answers the front end (``ledblinky prune`` fixes it).
    """
    if not config.ledblinky_dir:
        return Check(name="LED coverage", status=Status.INFO,
                     detail="ledblinky_dir not configured; skipping")

    from .ledblinky import audit_coverage
    from .ledblinky_library import (
        PRUNE_WARN_ENTRIES,
        Library,
        listxml_if_cached,
        load_live_inis,
        unused_entries,
        wheel_scope,
    )

    listxml = listxml_if_cached(config)
    library = Library()
    scope = wheel_scope(config, listxml=listxml)

    children: list[Check] = []
    live = load_live_inis(config)
    unused = unused_entries(config, scope, live=live)
    if unused.controls >= PRUNE_WARN_ENTRIES:
        children.append(Check(
            name="Entries for games in no wheel", status=Status.WARN,
            detail=(f"{unused.controls} of {unused.controls_total} controls.ini entries "
                    f"({unused.colors} of {unused.colors_total} in Colors.ini); LEDBlinky loads "
                    "them all at startup, delaying its lights"),
            fix="spindoctor ledblinky prune --apply",
        ))

    def done(status: Status, detail: str, fix: Optional[str] = None) -> Check:
        return Check(name="LED coverage", status=_worst([status] + [c.status for c in children]),
                     detail=detail, fix=fix, children=children)

    if not listxml and not library:
        if not config.mame_executable:
            return done(Status.INFO, "mame_executable not configured; skipping")
        return done(Status.INFO, "MAME control data not cached (won't run -listxml from doctor)",
                    "spindoctor ledblinky audit")

    roms = scope.names()
    if not roms:
        return done(Status.INFO, "no wheel uses MAME ROM names; skipping")

    rows = audit_coverage(config, roms, library=library, listxml=listxml, scope=scope, live=live)
    counts: dict[str, int] = {}
    for r in rows:
        counts[r.status] = counts.get(r.status, 0) + 1
    covered = counts.get("covered", 0)
    from_library = counts.get("from-library", 0)
    would = counts.get("would-synth", 0) + from_library
    detail = (f"{covered}/{len(roms)} covered (wheel games and their parents) · {would} could be generated"
              + (f" ({from_library} from SpinDoctor's library)" if from_library else "")
              + f" · {counts.get('no-input', 0)} no-input · "
              f"{counts.get('missing', 0)} no data"
              + ("" if listxml else " (MAME data not cached: library only)"))
    if would:
        return done(Status.WARN, detail, "spindoctor ledblinky generate --apply")
    return done(Status.OK, detail)


# ─── ServoStik ────────────────────────────────────────────────────────────────
#
# An Ultimarc ServoStik turns its restrictor between 4-way and 8-way on command.
# LEDBlinky switches it at game start when its Settings.ini has [JDR]
# UseServoStik=1.  RocketLauncher switches it when [Ultimarc] ServoStik_Enabled
# is 4 or 8 (Shared.ahk, before the module runs) or auto (the module does it,
# if it calls ServoStik(): the MAME module picks each game's mode from MAME's
# own data), and again as each game exits with ServoStik_Exit_Mode 4 or 8.
# With both on, two programs switch the stick at every launch, and whichever
# comes last decides the mode the game gets.


@dataclass
class _ServoStikWheel:
    """How RocketLauncher switches the ServoStik for one wheel's games."""
    system: str
    launch: str = ""                     # "4", "8", "auto" (a module that switches it) or ""
    launch_ini: Optional[Path] = None    # where ServoStik_Enabled comes from
    exit_mode: str = ""                  # "4", "8" or ""
    exit_ini: Optional[Path] = None
    #: Game Options.ini: lower-cased game -> its own "4", "8" or "auto"
    games: dict = field(default_factory=dict)
    game_options: Optional[Path] = None

    @property
    def switches(self) -> bool:
        return bool(self.launch or self.games)


def _rl_servostik_wheels(rl_dir: Path) -> "tuple[list[_ServoStikWheel], Path]":
    """Every RocketLauncher system (a ``Settings`` folder with its emulator
    settings), with how RocketLauncher switches the ServoStik for it, and the
    ``Global RocketLauncher.ini`` path.

    ``ServoStik_Enabled`` and ``ServoStik_Exit_Mode`` under ``[Ultimarc]`` come
    from the system's own ``RocketLauncher.ini`` unless missing or
    ``use_global``, then from ``Global RocketLauncher.ini`` (RocketLauncher's
    default is ``false``).  A game's section in the system's ``Game Options.ini``
    can set its own ``ServoStik_Enabled``.  ``auto`` counts only when the
    module of the system's default emulator calls ``ServoStik()``: other
    modules leave the stick alone.  Diagnosis only.
    """
    import re

    look = _RomLookup(rl_dir)
    global_ini = look.settings_dir / "Global RocketLauncher.ini"
    glob = _read_rl_ini(global_ini).get("ultimarc", {})
    calls = re.compile(r"\bServoStik\s*\(", re.I)
    module_calls: dict[str, bool] = {}

    def module_switches(system: str) -> bool:
        src = look.source(system)
        if src is None or not src.emulator:
            return False
        path = look.module_file(src)
        if path is None:
            return True   # can't be read on this OS: take RocketLauncher's word for auto
        key = os.path.normcase(str(path))
        if key not in module_calls:
            try:
                module_calls[key] = bool(calls.search(_read_windows_text(path)))
            except OSError:
                module_calls[key] = False   # no module: no game starts at all
        return module_calls[key]

    try:
        with os.scandir(look.settings_dir) as it:
            systems = sorted((e.name for e in it if e.is_dir()), key=str.lower)
    except OSError:
        systems = []
    wheels: list[_ServoStikWheel] = []
    for system in systems:
        if look.system(system) is None:
            continue   # no emulator settings: RocketLauncher starts nothing here
        own_ini = look.settings_dir / system / "RocketLauncher.ini"
        own = _read_rl_ini(own_ini).get("ultimarc", {})
        picked: dict[str, tuple[str, Path]] = {}
        for key in ("servostik_enabled", "servostik_exit_mode"):
            v = own.get(key)
            if v is None or v.strip().lower() == "use_global":
                picked[key] = (glob.get(key, "false").strip().lower(), global_ini)
            else:
                picked[key] = (v.strip().lower(), own_ini)
        launch, launch_ini = picked["servostik_enabled"]
        exit_mode, exit_ini = picked["servostik_exit_mode"]
        w = _ServoStikWheel(system)
        if exit_mode in ("4", "8"):
            w.exit_mode, w.exit_ini = exit_mode, exit_ini
        if launch in ("4", "8") or (launch == "auto" and module_switches(system)):
            w.launch, w.launch_ini = launch, launch_ini
        options = look.settings_dir / system / "Game Options.ini"
        for game, keys in _read_rl_ini(options).items():
            mode = keys.get("servostik_enabled", "").strip().lower()
            if mode in ("4", "8") or (mode == "auto" and module_switches(system)):
                w.games[game] = mode
                w.game_options = options
        wheels.append(w)
    return wheels, global_ini


def _some(names: "list[str]", shown: int = 3) -> str:
    """``A, B, C and 4 more``."""
    if len(names) <= shown:
        return ", ".join(names)
    return ", ".join(names[:shown]) + f" and {len(names) - shown} more"


def _servostik_rl_mode(w: _ServoStikWheel) -> str:
    """What RocketLauncher does with the stick for *w*, in words."""
    parts = []
    if w.launch == "auto":
        parts.append("auto (the module sets each game's mode)")
    elif w.launch:
        parts.append(f"{w.launch}-way at every launch")
    if w.games:
        n = len(w.games)
        parts.append(f"{n} game{'s' if n != 1 else ''} set in Game Options.ini")
    if w.exit_mode:
        parts.append(f"{w.exit_mode}-way when a game exits")
    return ", ".join(parts)


def check_servostik(config: Config) -> Check:
    """A ServoStik that LEDBlinky and RocketLauncher both switch.

    LEDBlinky (``[JDR] UseServoStik=1`` in its ``Settings.ini``) and
    RocketLauncher (``[Ultimarc] ServoStik_Enabled`` 4, 8 or auto, see
    :func:`_rl_servostik_wheels`) can each switch an Ultimarc ServoStik between
    4-way and 8-way as a game starts.  With both on they race at every launch
    and the stick can end in the wrong mode.  That is a WARN, with one child for
    the wheels that take RocketLauncher's global value and one for each wheel
    with its own (INFO for a wheel that is hidden or not on the Main Menu).

    LEDBlinky's switch is all or nothing, so the check names one to keep for
    the whole cabinet: LEDBlinky when its controls data marks 2-way or 4-way
    games (:func:`spindoctor.ledblinky.servostik_four_way_games`) on wheels
    where RocketLauncher sets one mode for every game; RocketLauncher when it
    is on auto somewhere (the module takes each game's ways from the game's
    own data: MAME's, for the MAME module), when it sets 4-way for a wheel
    LEDBlinky knows no 4-way game on, or when LEDBlinky knows none at all.
    Only one on: INFO.  Neither: OK.  Diagnosis only: these are the user's
    settings, so the fix names the file and key to edit.
    """
    name = "ServoStik"
    led_ini = Path(config.ledblinky_dir) / "Settings.ini" if config.ledblinky_dir else None
    rl_dir = Path(config.rocketlauncher_dir) if config.rocketlauncher_dir else None
    if rl_dir is not None and not rl_dir.is_dir():
        rl_dir = None
    if led_ini is None and rl_dir is None:
        return Check(name=name, status=Status.INFO,
                     detail="ledblinky_dir and rocketlauncher_dir not configured; skipping")
    led_on = led_ini is not None and _read_rl_ini(led_ini).get("jdr", {}).get(
        "useservostik", "").strip().lower() in ("1", "true")
    wheels, global_ini = _rl_servostik_wheels(rl_dir) if rl_dir is not None else ([], None)
    rl_on = [w for w in wheels if w.switches]
    unread = (" (ledblinky_dir not configured, so LEDBlinky's own switch wasn't read)" if led_ini is None
              else " (rocketlauncher_dir not configured, so RocketLauncher's wasn't read)" if rl_dir is None
              else "")

    # Wheels a player can't reach are listed apart and don't decide which to keep.
    mm_path = config.databases_dir / "Main Menu" / "Main Menu.xml" if config.hyperspin_dir else None
    on_menu = {w.lower() for w in _main_menu_wheels(mm_path)} if mm_path is not None else set()
    hidden = {w.lower() for w in _hidden_main_menu_wheels(mm_path)} if on_menu else set()

    def reachable(system: str) -> bool:
        return not on_menu or (system.lower() in on_menu and system.lower() not in hidden)

    deciding = [w for w in rl_on if reachable(w.system)] or rl_on
    # ServoStik_Exit_Mode alone switches the stick after the game, not as it starts.
    exits = sorted({w.exit_mode for w in ([w for w in wheels if reachable(w.system)] or wheels) if w.exit_mode})
    on_exit = " or ".join(f"{m}-way" for m in exits)
    if not rl_on:
        after = f" (RocketLauncher sets it {on_exit} when a game exits)" if on_exit else ""
        if not led_on:
            return Check(name=name, status=Status.OK, detail=(
                "neither LEDBlinky nor RocketLauncher switches a ServoStik as games start" + after + unread))
        return Check(name=name, status=Status.INFO, detail=(
            "LEDBlinky alone switches the ServoStik as games start ([JDR] UseServoStik=1): 4-way for games "
            "its controls data marks 2-way or 4-way, 8-way for the rest" + after + unread))
    if not led_on:
        modes: list[str] = []
        for label, test in (("auto", lambda w: w.launch == "auto"),
                            ("4-way at every launch", lambda w: w.launch == "4"),
                            ("8-way at every launch", lambda w: w.launch == "8"),
                            ("per game (Game Options.ini)", lambda w: not w.launch and w.games)):
            hit = [w.system for w in deciding if test(w)]
            if hit:
                modes.append(f"{label} on {len(hit)} wheel{'s' if len(hit) != 1 else ''} ({_some(hit)})")
        return Check(name=name, status=Status.INFO, detail=(
            "RocketLauncher alone switches the ServoStik: " + "; ".join(modes)
            + (f"; {on_exit} when a game exits" if on_exit else "") + unread))

    # Both on.  LEDBlinky's switch is all or nothing: one is kept for every wheel.
    from .ledblinky import servostik_four_way_games

    four = servostik_four_way_games(config, [w.system for w in rl_on])
    rl_auto = [w.system for w in deciding if w.launch == "auto" or "auto" in w.games.values()]
    four_way_blind = [w.system for w in deciding
                      if (w.launch == "4" or "4" in w.games.values()) and not four[w.system]]
    led_knows = [w.system for w in deciding if four[w.system]]
    keep_led = not rl_auto and not four_way_blind and bool(led_knows)
    if keep_led:
        why = (f"LEDBlinky's: its controls data marks 2-way and 4-way games on {_some(led_knows)}, "
               "where RocketLauncher sets one mode for every game")
        fix = "Turn RocketLauncher's switching off, as each wheel below says"
    else:
        if rl_auto:
            why = (f"RocketLauncher's: it is on auto for {_some(rl_auto)}, where the emulator's module "
                   "sets each game's mode from the game's own data (MAME's, for the MAME module)")
        elif four_way_blind:
            why = (f"RocketLauncher's: it sets 4-way for {_some(four_way_blind)}, where LEDBlinky's "
                   "controls data marks no game 2-way or 4-way, so LEDBlinky would set 8-way")
        else:
            why = ("RocketLauncher's: LEDBlinky's controls data marks no game 2-way or 4-way on these "
                   "wheels, so it would set 8-way for every game")
        fix = f"Set UseServoStik=0 under [JDR] in {led_ini}, with LEDBlinky and HyperSpin closed"

    def rl_off(w: _ServoStikWheel) -> Optional[str]:
        """The edits that stop RocketLauncher switching the stick for *w*."""
        by_file: dict[Path, list[str]] = {}
        if w.launch:
            by_file.setdefault(w.launch_ini, []).append("ServoStik_Enabled=false")
        if w.exit_mode:
            by_file.setdefault(w.exit_ini, []).append("ServoStik_Exit_Mode=false")
        edits = [f"set {' and '.join(keys)} under [Ultimarc] in {ini}" for ini, keys in by_file.items()]
        if w.games:
            n = len(w.games)
            edits.append(f"set ServoStik_Enabled=false for its {n} game{'s' if n != 1 else ''} in {w.game_options}")
        return "; ".join(edits) or None

    def led_says(systems: "list[str]") -> str:
        knows = [s for s in systems if four[s]]
        if len(systems) == 1:
            n = len(four[systems[0]])
            return (f"LEDBlinky: 4-way for {n} game{'s' if n != 1 else ''} its controls data marks 2-way or "
                    "4-way, 8-way for the rest" if n
                    else "LEDBlinky: 8-way for every game (its controls data marks none 2-way or 4-way)")
        if not knows:
            return "LEDBlinky: 8-way for every game (its controls data marks none 2-way or 4-way on these wheels)"
        return f"LEDBlinky's controls data marks 2-way or 4-way games on {len(knows)} of them ({_some(knows)})"

    parent = Check(name=name, status=Status.OK, fix=fix)
    # Wheels that take every ServoStik value from Global RocketLauncher.ini share one row.
    inherit = [w for w in rl_on if w.launch_ini == global_ini and not w.games
               and (not w.exit_mode or w.exit_ini == global_ini)]
    if inherit:
        shown = [w.system for w in inherit if reachable(w.system)]
        listed = shown or [w.system for w in inherit]
        node = Check(
            name=f"{global_ini.name} ({len(listed)} wheel{'s' if len(listed) != 1 else ''})",
            status=Status.WARN if shown else Status.INFO,
            detail=(f"{_some(listed)} {'take' if len(listed) != 1 else 'takes'} its values. "
                    f"RocketLauncher: {_servostik_rl_mode(inherit[0])}; "
                    + led_says([w.system for w in inherit])),
            fix=rl_off(inherit[0]) if keep_led else None,
        )
        parent.children.append(node)
    for w in rl_on:
        if w in inherit:
            continue
        node = Check(name=w.system, status=Status.WARN,
                     detail=f"RocketLauncher: {_servostik_rl_mode(w)}; {led_says([w.system])}",
                     fix=rl_off(w) if keep_led else None)
        if not reachable(w.system):
            node.name += " (wheel hidden or not on the Main Menu)"
            _cap_at_info(node)
        parent.children.append(node)
    parent.status = _worst(c.status for c in parent.children)
    n = len([w for w in rl_on if reachable(w.system)]) or len(rl_on)
    parent.detail = (f"LEDBlinky ([JDR] UseServoStik=1) and RocketLauncher both switch the ServoStik between "
                     f"4-way and 8-way as games start, on {n} wheel{'s' if n != 1 else ''}: they race, and the "
                     f"stick can end in the wrong mode. Keep {why}")
    return parent


def _mmss(seconds: float) -> str:
    return f"{int(seconds // 60)}:{int(seconds % 60):02d}"


def _intro_clip_length_checks(config: Config) -> "list[Check]":
    """Can the logon swap wait out every clip in the pool?

    HyperSpin holds ``intro_video_target`` open while the clip plays, and the
    swap retries for that clip's length plus a margin, up to
    ``SWAP_RETRY_MAX_SECONDS``. A longer clip makes the swap fail at every
    boot it's the one playing; a clip whose length can't be read gets the
    old fixed 3 minutes. Reads only each file's header.
    """
    from .introvideo import (
        SWAP_RETRY_ATTEMPTS,
        SWAP_RETRY_DELAY_SECONDS,
        SWAP_RETRY_MARGIN_SECONDS,
        SWAP_RETRY_MAX_SECONDS,
        pool_clip_lengths,
    )

    lengths = pool_clip_lengths(config)
    out: list[Check] = []
    if lengths.too_long:
        shown = ", ".join(f"{name} ({_mmss(s)})" for name, s in lengths.too_long[:3])
        more = f" and {len(lengths.too_long) - 3} more" if len(lengths.too_long) > 3 else ""
        out.append(Check(
            name="clip length", status=Status.WARN,
            detail=(f"{len(lengths.too_long)} clip(s) too long for the logon swap to wait out "
                    f"(it waits at most {_mmss(SWAP_RETRY_MAX_SECONDS)}): {shown}{more}"),
            fix=f'spindoctor introvideo remove "{lengths.too_long[0][0]}" --apply',
        ))
    elif lengths.longest:
        wait = min(lengths.longest_seconds + SWAP_RETRY_MARGIN_SECONDS, SWAP_RETRY_MAX_SECONDS)
        wait = max(wait, SWAP_RETRY_ATTEMPTS * SWAP_RETRY_DELAY_SECONDS)
        out.append(Check(
            name="clip length", status=Status.OK,
            detail=(f"longest clip {_mmss(lengths.longest_seconds)} ({lengths.longest}); "
                    f"the logon swap waits up to {_mmss(wait)} for it"),
        ))
    if lengths.unreadable:
        shown = ", ".join(lengths.unreadable[:3])
        more = f" and {len(lengths.unreadable) - 3} more" if len(lengths.unreadable) > 3 else ""
        out.append(Check(
            name="clip length (unread)", status=Status.INFO,
            detail=(f"{len(lengths.unreadable)} video(s) whose length can't be read (only MP4 / M4V / "
                    f"MOV are): {shown}{more}. While one of them plays, the swap waits as long as for "
                    f"the longest clip it can read, and at least "
                    f"{_mmss(SWAP_RETRY_ATTEMPTS * SWAP_RETRY_DELAY_SECONDS)}"),
            fix=("convert them to MP4, or have the logon swap wait longer after the intro ends: "
                 "spindoctor introvideo install-autorun --delay-minutes <N> --apply"),
        ))
    return out


def check_intro_video(config: Config) -> Check:
    """Health of the intro-video randomizer (opt-in feature).

    Catches failures that otherwise have *no* symptom until someone notices the
    boot video stopped changing: an empty pool (``introvideo swap`` is a silent
    no-op by design), a target whose folder no longer exists, and a logon
    auto-run task that's registered but stale (points at an old install after a
    portable upgrade — re-running ``install-autorun`` fixes it in place). Also
    videos in rotation HyperSpin can't play (the swap skips them), and a target
    it can't play, which leaves HyperSpin on a black screen at start-up until a
    key is pressed (``introvideo.intro_problem``; headers only).
    """
    if not config.intro_randomizer_dir and not config.intro_video_target:
        return Check(name="Intro video", status=Status.INFO,
                     detail="not configured (optional feature)")

    parent = Check(name="Intro video", status=Status.OK)

    if config.intro_randomizer_dir:
        pool_dir = Path(config.intro_randomizer_dir)
        if not pool_dir.exists():
            parent.children.append(Check(
                name="pool", status=Status.WARN,
                detail=f"intro_randomizer_dir missing: {pool_dir}",
                fix="spindoctor config set intro_randomizer_dir <path>",
            ))
        else:
            from .introvideo import CONVERT_COMMAND, list_videos
            enabled = [v for v in list_videos(config) if v.enabled]
            playable = [v for v in enabled if v.problem is None]
            bad = [v for v in enabled if v.problem]
            if not enabled:
                parent.children.append(Check(
                    name="pool", status=Status.WARN,
                    detail="pool is empty — introvideo swap is a silent no-op",
                    fix="spindoctor introvideo add <video-file>",
                ))
            elif not playable:
                parent.children.append(Check(
                    name="pool", status=Status.WARN,
                    detail=(f"none of the {len(enabled)} video(s) in rotation can play in HyperSpin — "
                            "introvideo swap picks nothing and leaves the target as it is"),
                    fix=CONVERT_COMMAND,
                ))
            else:
                parent.children.append(Check(
                    name="pool", status=Status.OK,
                    detail=f"{len(playable)} video(s) in rotation",
                ))
                parent.children.extend(_intro_clip_length_checks(config))
            if bad:
                shown = "; ".join(f"{v.filename} ({v.problem})" for v in bad[:3])
                more = f"; and {len(bad) - 3} more" if len(bad) > 3 else ""
                parent.children.append(Check(
                    name="can't play", status=Status.WARN,
                    detail=(f"{len(bad)} video(s) in rotation HyperSpin can't play, so the swap "
                            f"skips {'it' if len(bad) == 1 else 'them'}: {shown}{more}"),
                    fix=CONVERT_COMMAND,
                ))

    if config.intro_video_target:
        target = Path(config.intro_video_target)
        if not target.parent.exists():
            parent.children.append(Check(
                name="target", status=Status.WARN,
                detail=f"target folder does not exist: {target.parent}",
                fix="spindoctor config set intro_video_target <path>",
            ))
        else:
            from .introvideo import target_problem
            problem = target_problem(config)
            if problem:
                parent.children.append(Check(
                    name="target", status=Status.WARN,
                    detail=(f"{target.name} is {problem}: HyperSpin can't play it, and may sit on a "
                            "black screen until a key is pressed"),
                    fix="spindoctor introvideo swap --apply",
                ))

    # Logon auto-run task staleness (Windows-only; skip elsewhere silently).
    try:
        from .introvideo import autorun_status
        st = autorun_status()
        if st.registered and st.stale:
            parent.children.append(Check(
                name="auto-run", status=Status.WARN,
                detail="logon task is out of date (an older SpinDoctor set it up, or a file it runs is gone)",
                fix="spindoctor introvideo install-autorun --apply",
            ))
    except Exception:  # noqa: BLE001 — NotSupportedError off-Windows, etc.
        pass

    parent.status = _worst(c.status for c in parent.children)
    return parent


@dataclass
class _HelperFolder:
    """A folder `install-tools` may have written its .bat helpers to."""

    folder: Path
    system: Optional[str] = None   # the --add-to-system wheel, None for the Tools menu
    wired: bool = False            # a PCLauncher module INI section runs a .bat here
    system_default: bool = False   # where --add-to-system writes without --output-dir


def _rl_local_path(value: str, rl_dir: Path) -> Optional[Path]:
    """A path from a RocketLauncher INI as a local path (a relative one from the
    RocketLauncher folder); None for an absolute Windows path checked off Windows."""
    from pathlib import PureWindowsPath

    pw = PureWindowsPath(value)
    if pw.drive:
        return Path(os.path.normpath(value)) if os.name == "nt" else None
    if os.path.isabs(value):
        return Path(os.path.normpath(value))
    return Path(os.path.normpath(os.path.join(str(rl_dir), *pw.parts)))


def _install_tools_folders(rl_dir: Path) -> list[_HelperFolder]:
    """Every folder `install-tools` writes its helpers to that can be found.

    The Tools-menu default first, then for each PCLauncher system (a
    ``Modules\\PCLauncher\\<System>.ini`` module INI or ``<System>\\`` folder)
    the folders ``--add-to-system`` uses: those of the ``.bat`` files its
    module INI's helper sections run, the first ``Rom_Path`` entry of
    ``Settings\\<System>\\Emulators.ini`` (where a run without ``--apply``
    leaves the ``.bat`` files too) and ``Modules\\PCLauncher\\<System>\\``.
    """
    from .toolkit_helpers import ALL_NAMES

    tool_sections = {n.lower() for n in ALL_NAMES}
    out = [_HelperFolder(rl_dir / "Modules" / "HyperLaunch" / "Tools" / "spindoctor")]
    pcl = rl_dir / "Modules" / "PCLauncher"
    try:
        with os.scandir(pcl) as it:
            entries = sorted(it, key=lambda e: e.name.lower())
    except OSError:
        entries = []
    systems: dict[str, str] = {}
    for entry in entries:
        if entry.is_dir():
            systems.setdefault(entry.name.lower(), entry.name)
        elif entry.name.lower().endswith(".ini"):
            systems.setdefault(entry.name[:-4].lower(), entry.name[:-4])
    for system in systems.values():
        for name, values in _read_rl_ini(pcl / f"{system}.ini").items():
            app = values.get("application", "")
            if name in tool_sections and app.lower().endswith(".bat"):
                bat = _rl_local_path(app, rl_dir)
                if bat is not None:
                    out.append(_HelperFolder(bat.parent, system, wired=True))
        rom_path = next((v["rom_path"] for v in _read_rl_ini(
            rl_dir / "Settings" / system / "Emulators.ini").values() if v.get("rom_path")), "")
        first = rom_path.split("|")[0].strip()
        default = _rl_local_path(first, rl_dir) if first else pcl / system
        if default is not None:
            out.append(_HelperFolder(default, system, system_default=True))
        if first:
            out.append(_HelperFolder(pcl / system, system))
    return out


def _bat_programs(bat: Path, read=_read_windows_text) -> list[str]:
    """The quoted ``.exe`` paths a ``.bat`` file runs, in order, comments skipped.

    Matches every format `install-tools` has written: v3's ``start "" /B /WAIT
    "<exe>" --run-tool spindoctor-fav …``, the per-tool ``"<install
    folder>\\spindoctor-fav.exe"`` of v2, with or without ``start``.  A source
    install's helpers call bare names from PATH and have none.  *read* gives
    the file's text.
    """
    import re

    try:
        text = read(bat)
    except OSError:
        return []
    out: list[str] = []
    for line in text.splitlines():
        s = line.strip().lstrip("@").strip()
        low = s.lower()
        if low.startswith("::") or low == "rem" or low.startswith(("rem ", "rem\t")):
            continue
        for exe in re.findall(r'"([^"]+?\.exe)"', s, flags=re.IGNORECASE):
            if exe not in out:
                out.append(exe)
    return out


def _helper_programs(bat: Path) -> list[str]:
    """The programs a cabinet helper runs now: :func:`_bat_programs`, with one
    that is gone replaced by the EXE the helper falls back to."""
    from ._runtime import EXE_PATH_FILE, remembered_exe

    programs = _bat_programs(bat)
    try:
        follows = EXE_PATH_FILE in _read_windows_text(bat)
    except OSError:
        follows = False
    last = remembered_exe() if follows else None
    if last is None:
        return programs
    return [last if "%" not in exe and _pc_app_exists(exe) is False else exe for exe in programs]


def check_refresh_helpers(config: Config) -> Check:
    """Do the .bat helpers `install-tools` wrote still find SpinDoctor?

    They run SpinDoctor by full path: v3 ``"<the EXE that ran install-tools>"
    --run-tool spindoctor-fav …``, v2 ``"<install folder>\\spindoctor-fav.exe"``.
    Portable installs unzip each release into a new folder, so once the old
    one is gone every helper fails, from the Tools menu, a Toolkit wheel or a
    scheduled task, and the wheels stop refreshing while nothing else looks
    wrong.  Helpers written since 4.0 then use the EXE opened last, so they
    fail only when that one is gone too.  Re-running `install-tools` the same
    way, with the same helpers, rewrites them.  Reads only the ``.bat`` files and RocketLauncher INIs;
    diagnosis only.
    """
    if not config.rocketlauncher_dir:
        return Check(name="SpinDoctor helpers", status=Status.INFO,
                     detail="rocketlauncher_dir not set; skipping")
    from pathlib import PureWindowsPath

    from . import toolkit_helpers as th

    # One row per folder; what two finds of the same wheel's folder say is merged.
    merged: dict[str, _HelperFolder] = {}
    for hf in _install_tools_folders(Path(config.rocketlauncher_dir)):
        key = os.path.normcase(os.path.normpath(str(hf.folder)))
        first = merged.setdefault(key, hf)
        if first is not hf and first.system is not None and first.system.lower() == (hf.system or "").lower():
            first.wired |= hf.wired
            first.system_default |= hf.system_default
    parent = Check(name="SpinDoctor helpers", status=Status.OK)
    for hf in merged.values():
        bats = [hf.folder / f"{stem}.bat" for stem in sorted(th.ALL_NAMES)
                if (hf.folder / f"{stem}.bat").is_file()]
        if not bats:
            continue
        missing: list[str] = []
        present: list[str] = []
        broken = 0
        for bat in bats:
            bad = False
            for exe in _helper_programs(bat):
                if "%" in exe:
                    continue  # an environment variable: can't be checked here
                if not PureWindowsPath(exe).drive and not os.path.isabs(exe):
                    exe = os.path.normpath(os.path.join(str(bat.parent), exe))
                exists = _pc_app_exists(exe)
                if exists is False:
                    bad = True
                    if exe not in missing:
                        missing.append(exe)
                elif exists and exe not in present:
                    present.append(exe)
            broken += bad
        name = hf.system or "Tools menu"
        where = f"{len(bats)} helper(s) in {hf.folder}"
        if missing:
            # Re-run install-tools with the same helpers, folder and wheel.
            names = {th.MERGED.get(b.stem, b.stem) for b in bats}
            tools = th.tool_option([h for h in th.HELPERS if h.name in names])
            fix = "spindoctor install-tools " + tools
            if hf.system is not None:
                if not hf.system_default:
                    fix += f' --output-dir "{hf.folder}"'
                fix += f' --add-to-system "{hf.system}" --apply'
                if not hf.wired:
                    # Left by a wheel install run without --apply (older
                    # versions wrote the .bat files then): no wheel entry
                    # runs them, so they can go instead.  An unwired folder
                    # is the Rom_Path one or Modules\PCLauncher\<System>,
                    # and uninstall-tools looks in both.
                    fix = (f"{fix} to put them on the wheel, or remove them: "
                           f'spindoctor uninstall-tools {tools} --add-to-system "{hf.system}" --apply')
            else:
                fix += " --apply"
            if len(missing) == 1:
                detail = f"{broken} of {where} run {missing[0]}, which no longer exists"
            else:
                detail = (f"{broken} of {where} run programs that no longer exist "
                          f"({missing[0]} and {len(missing) - 1} more)")
            parent.children.append(Check(name=name, status=Status.WARN, detail=detail, fix=fix))
        elif present:
            more = f" and {len(present) - 1} more" if len(present) > 1 else ""
            parent.children.append(Check(
                name=name, status=Status.OK, detail=f"{where} run {present[0]}{more}",
            ))
        else:
            parent.children.append(Check(
                name=name, status=Status.INFO,
                detail=f"{where} run no program that can be checked here (commands from PATH)",
            ))
    if not parent.children:
        return Check(name="SpinDoctor helpers", status=Status.INFO,
                     detail="no install-tools helpers found (optional)")
    parent.status = _worst(c.status for c in parent.children)
    return parent


def check_idle_tour(config: Config) -> Check:
    """Will the idle tour start with HyperSpin, and see what it needs?

    `install-tools --tool idle-tour --apply` adds ``Idle Tour.bat`` to the
    ``[Startup]`` list of HyperSpin's Startup Script, which stops at the first
    missing number.  The tour changes wheels only while HyperSpin's own idle
    mode runs (``Settings\\Settings.ini`` ``[AttractMode] Active=true``) and
    reads where HyperSpin is from its LEDBlinky calls in ``log.txt``
    (``[LEDBlinky] Active=true``).  Diagnosis only.
    """
    from . import startup_script as ss
    from . import toolkit_helpers as th
    from ._text import read_editable_text
    from .idle_tour import SETTINGS_FILE, hyperspin_setting, other_tours, read_settings, single_mode

    name = "Idle tour"
    bat_name = f"{th.find('idle-tour').name}.bat"
    install = "spindoctor install-tools --tool idle-tour --apply"
    script = ss.find(config.hyperspin_dir)
    items = ss.entries(read_editable_text(script.path)) if script.path else []
    entry = next((e for e in items if e.target.strip().strip('"').lower() == bat_name.lower()), None)
    menu_bat = (Path(config.rocketlauncher_dir) / "Modules" / "HyperLaunch" / "Tools" / "spindoctor"
                / bat_name) if config.rocketlauncher_dir else None
    if entry is None and not (menu_bat is not None and menu_bat.is_file()):
        return Check(name=name, status=Status.INFO, detail="not installed (optional)")

    parent = Check(name=name, status=Status.OK)
    row = "Startup Script"
    if entry is None:
        if script.path is None:
            parent.children.append(Check(
                name=row, status=Status.WARN,
                detail=f"{menu_bat} is there, but nothing starts it: {script.problem}",
                fix=f"have HyperSpin's startup program run {bat_name} (hidden) each time HyperSpin starts"))
        else:
            parent.children.append(Check(
                name=row, status=Status.WARN,
                detail=f"{script.path.name} doesn't start {bat_name}", fix=install))
    else:
        last = ss.runs_to(items)
        # The Startup Script runs each entry from its folder, its own when relative.
        folder = Path(entry.working_dir.strip().strip('"') or ".")
        if not folder.is_absolute():
            folder = script.path.parent / folder
        target = Path(entry.target.strip().strip('"'))
        bat = target if target.is_absolute() else folder / target
        gone = [exe for exe in (_helper_programs(bat) if bat.is_file() else [])
                if "%" not in exe and _pc_app_exists(exe) is False]
        if entry.number > last:
            parent.children.append(Check(
                name=row, status=Status.WARN,
                detail=(f"[Startup] entry {entry.number} comes after a gap at {last + 1}: the Startup "
                        "Script stops at the first missing number, so the tour never starts"),
                fix=f"number the [Startup] entries in {script.path} 1, 2, 3 … without gaps"))
        elif _pc_app_exists(str(bat)) is False:
            parent.children.append(Check(
                name=row, status=Status.WARN,
                detail=f"[Startup] entry {entry.number} runs {bat}, which doesn't exist", fix=install))
        elif gone:
            # SpinDoctor moved or upgraded into a new folder: rewrite the .bat where it is.
            fix = "spindoctor install-tools --tool idle-tour"
            if menu_bat is None or (os.path.normcase(str(bat.resolve()))
                                    != os.path.normcase(str(menu_bat.resolve()))):
                fix += f' --output-dir "{bat.parent}"'
            fix += " --apply"
            parent.children.append(Check(
                name=row, status=Status.WARN,
                detail=f"{bat.name} runs {gone[0]}, which no longer exists", fix=fix))
        else:
            parent.children.append(Check(
                name=row, status=Status.OK,
                detail=f"starts it with HyperSpin ([Startup] entry {entry.number} in {script.path.name})"))
            settings_file = bat.parent / SETTINGS_FILE
            if not read_settings(settings_file).enabled:
                parent.children.append(Check(
                    name="Settings", status=Status.INFO,
                    detail=f"switched off (Enabled=0 in {settings_file})"))
    attract = hyperspin_setting(config.hyperspin_dir, "AttractMode", "Active")
    if attract.strip().lower() != "true":
        parent.children.append(Check(
            name="HyperSpin idle mode", status=Status.WARN,
            detail=(f"off ([AttractMode] Active={attract or '(not set)'}): the tour only changes "
                    "wheels while it runs"),
            fix="Settings\\Settings.ini [AttractMode] Active=true (edit it with HyperSpin closed)"))
    else:
        wait = hyperspin_setting(config.hyperspin_dir, "AttractMode", "Time")
        parent.children.append(Check(
            name="HyperSpin idle mode", status=Status.OK,
            detail=f"on, after {wait} s with no input" if wait else "on"))
    led = hyperspin_setting(config.hyperspin_dir, "LEDBlinky", "Active")
    if led.strip().lower() != "true":
        parent.children.append(Check(
            name="LEDBlinky calls", status=Status.WARN,
            detail=(f"off ([LEDBlinky] Active={led or '(not set)'}): HyperSpin's log.txt then shows "
                    "no selections or idle spins, so the tour does nothing"),
            fix="Settings\\Settings.ini [LEDBlinky] Active=true (edit it with HyperSpin closed)"))
    single = single_mode(config.hyperspin_dir)
    if single:
        parent.children.append(Check(
            name="HyperSpin menu mode", status=Status.WARN,
            detail=f"{single}, so the tour presses nothing",
            fix="Settings\\Settings.ini [Main] Menu_Mode=multi, or uninstall-tools --tool idle-tour --apply"))
    others = other_tours(items, bat_name)
    if others:
        parent.children.append(Check(
            name="Another idle tour", status=Status.WARN,
            detail=(f"{script.path.name} also starts {others[0]}: two tours press keys over "
                    "each other"),
            fix=f"take one of them out of [Startup] in {script.path}"))
    parent.status = _worst(c.status for c in parent.children)
    return parent


#: How many files a wheel's Media file contents row names.
_BAD_MEDIA_SHOWN = 10


def check_media_file_contents(config: Config, videos: Optional[_VideoScan] = None) -> Check:
    """Media files named as a video or picture that hold neither.

    HyperSpin goes by a file's name: ``Media\\<System>\\Video\\<game>.mp4``
    is the game's video, whatever is in it.  Scrapers leave files there that
    hold nothing it can show: an empty file, a few bytes, or text such as
    ``NOMEDIA`` where a site had no video.  HyperSpin then shows nothing
    (no video, a blank picture), while every check by file name counts the
    media as there.

    Reads the first bytes (:mod:`spindoctor.mediafiles`) of every video and
    picture in each ``Media\\<folder>\\Video`` and
    ``Media\\<folder>\\Images\\<folder>``, the Main Menu's and Frontend's
    included.  One WARN row per folder of ``Media`` with such files, naming
    each (where, file, what it holds).  Files of another kind of the same
    sort (an MP4 video named ``.flv``, a JPEG picture named ``.png``) show, as
    HyperSpin's Flash player goes by what a file holds: they're only counted,
    in one INFO row.  Diagnosis only.
    """
    from . import mediafiles

    name = "Media file contents"
    if not config.hyperspin_dir or not Path(config.hyperspin_dir).is_dir():
        return Check(name=name, status=Status.INFO, detail="hyperspin_dir not configured; skipping")
    media = Path(config.media_dir)

    def subfolders(folder: Path) -> list[Path]:
        try:
            with os.scandir(folder) as it:
                return sorted((Path(e.path) for e in it if e.is_dir()), key=lambda p: p.name.lower())
        except OSError:
            return []

    heads = videos.heads() if videos is not None else Heads()    # the videos opened already
    read = 0
    bad: dict[str, list[str]] = {}
    other: dict[tuple[str, str], list[str]] = {}    # (folder, note) -> wheel\file
    for wheel in subfolders(media):
        for place in [wheel / "Video"] + subfolders(wheel / "Images"):
            where = place.name if place.name == "Video" else f"Images\\{place.name}"
            try:
                with os.scandir(place) as it:
                    files = sorted(((e.name, e.path, e.stat()) for e in it
                                    if os.path.splitext(e.name)[1].lower() in mediafiles.NAMED and e.is_file()),
                                   key=lambda f: f[0].lower())
            except OSError:
                continue
            for file_name, path, info in files:
                read += 1
                found = mediafiles.check_file(Path(path), info.st_size, head=heads.get(path, info))
                if found.problem:
                    bad.setdefault(wheel.name, []).append(f"{where}\\{file_name}: {found.problem}")
                elif found.note:
                    other.setdefault((place.name, found.note), []).append(f"{wheel.name}\\{file_name}")
    if not read:
        return Check(name=name, status=Status.INFO, detail=f"no videos or pictures found under {media}")

    parent = Check(name=name, status=Status.OK)
    for wheel_name, files in bad.items():
        shown = files[:_BAD_MEDIA_SHOWN]
        more = len(files) - len(shown)
        parent.children.append(Check(
            name=wheel_name, status=Status.WARN,
            detail=(f"{len(files)} file{'s' if len(files) != 1 else ''} with no picture or video in "
                    f"{'it' if len(files) == 1 else 'them'}: " + "; ".join(shown)
                    + (f"; and {more} more" if more else "")),
            fix=(f"move {'it' if len(files) == 1 else 'them'} out of {media / wheel_name}: the games then count as "
                 "missing that media, and fetch-media, media-scan or generate-media can fill it "
                 "(generate-media put-in and media-scan --apply also replace such a file, kept for undo)")))
    if other:
        total = sum(len(v) for v in other.values())
        parts = [f"{len(v):,} in {folder} ({note}{', ' + v[0] if len(v) == 1 else ''})"
                 for (folder, note), v in sorted(other.items(), key=lambda kv: -len(kv[1]))]
        parent.children.append(Check(
            name="Another kind than the name", status=Status.INFO,
            detail=(f"{total:,} file{'s' if total != 1 else ''} named as another kind of picture or video, "
                    "which HyperSpin shows all the same: " + "; ".join(parts))))
    n = sum(len(v) for v in bad.values())
    if n:
        parent.status = Status.WARN
        parent.detail = (f"{n} of {read:,} media files hold no picture or video, on {len(bad)} "
                         f"wheel{'s' if len(bad) != 1 else ''}, so HyperSpin shows nothing there")
    else:
        parent.detail = f"each of {read:,} media files holds a picture or video"
    return parent


def check_orphan_media(config: Config) -> Check:
    """Report leftover media files with no matching game (disk bloat).

    Diagnosis only, and INFO severity — orphan media doesn't break anything, it
    just wastes space.  Deleting is destructive, so this never touches files
    (doctor's contract is "never deletes ROMs/DBs/media"); it points at
    ``find-orphan-media``, which has its own preview and ``--apply`` gate.
    """
    if not config.hyperspin_dir or not Path(config.hyperspin_dir).is_dir():
        return Check(name="Orphan media", status=Status.INFO,
                     detail="hyperspin_dir not configured; skipping")

    from .orphan_media import MediaUse, find_orphan_media

    use = MediaUse(config)
    total = 0
    systems_hit = 0
    skipped = 0
    for system in get_systems(config):
        try:
            report = find_orphan_media(system, config, use)
        except Exception:  # noqa: BLE001 — a bad DB is check_databases' problem
            continue
        skipped += bool(report.skipped)
        n = len(report.orphans)
        if n:
            total += n
            systems_hit += 1

    if total == 0:
        return Check(name="Orphan media", status=Status.OK,
                     detail=f"none; {skipped} wheel(s) not checked (no readable database, or a ROM folder "
                            "that isn't there)" if skipped else "none")
    return Check(
        name="Orphan media", status=Status.INFO,
        detail=f"{total} orphan media file(s) across {systems_hit} system(s) — disk bloat",
        fix="spindoctor find-orphan-media --all   (preview; add --apply to remove)",
    )


# ─── orchestration ────────────────────────────────────────────────────────────


SLOW_CHECK_SECONDS = 5.0
# The checks that can repair what they find.
REPAIRS = ("Wheel wiring", "ROM paths", "Match cache", "Global Emulators.ini", "Media folders")


def planned_repairs(report: HealthReport) -> list[str]:
    """What ``doctor --apply`` would repair, from a *report* made without it."""
    planned: list[str] = []

    def visit(check: Check, path: list[str]) -> None:
        path = path + [check.name]
        if "doctor --apply" in (check.fix or ""):
            planned.append(f"{', '.join(path)}: {check.detail}")
        for child in check.children:
            visit(child, path)

    for check in report.checks:
        visit(check, [])
    return planned


def run_health_checks(config: Config, fix: bool = False,
                      on_slow: Optional[Callable[[str], None]] = None, repairs_only: bool = False) -> HealthReport:
    """Run every check, or with *repairs_only* the ones in :data:`REPAIRS`.
    *on_slow* gets the name of each check that is still running after
    :data:`SLOW_CHECK_SECONDS`, from another thread: the ones that open every
    video take minutes on a full cabinet."""
    report = HealthReport()

    def _safe(name: str, fn) -> None:
        """Run one check; a crash becomes a FAIL row, never a doctor crash.

        `doctor` is the tool you reach for *because* something is wrong, so a
        single check hitting an unexpected condition (a locked file, a
        permission error, a malformed INI it didn't anticipate) must not take
        down the whole report.
        """
        if repairs_only and name not in REPAIRS:
            return
        timer = None
        if on_slow is not None:
            timer = threading.Timer(SLOW_CHECK_SECONDS, on_slow, args=(name,))
            timer.daemon = True
            timer.start()
        try:
            report.add(fn())
        except Exception as e:  # noqa: BLE001
            report.add(Check(
                name=name, status=Status.FAIL,
                detail=f"check crashed: {type(e).__name__}: {e}",
            ))
        finally:
            if timer is not None:
                timer.cancel()

    with games_kept():
        _safe("Paths", lambda: check_paths(config))
        _safe("External binaries", lambda: check_binaries(config))
        _safe("lxml", check_lxml)
        _safe("Archive support", check_archive_support)
        _safe("Preview support", check_preview_support)
        _safe("HyperSpin databases", lambda: check_databases(config))
        _safe("Wheel wiring", lambda: check_wheel_wiring(config, fix, report.fixes_applied))
        _safe("PC games", lambda: check_pc_launchability(config))
        _safe("Casual Games", lambda: check_casual_games(config))
        _safe("PCLauncher INI text", lambda: check_pclauncher_ini_text(config))
        _safe("PC game programs", lambda: check_pc_game_programs(config))
        _safe("Emulator programs", lambda: check_emulator_programs(config))
        _safe("Game names read as 0", lambda: check_zero_game_names(config))
        _safe("ROM paths", lambda: check_rom_paths(config, fix, report.fixes_applied))
        _safe("HyperSpin ROMs only", lambda: check_hyperspin_roms_only(config))
        _safe("Video redirects", lambda: check_video_redirects(config))
        _safe("Spaces in game names", lambda: check_game_name_spaces(config))
        _safe("Wheel art", lambda: check_wheel_art(config))
        _safe("Letter art", lambda: check_letter_art(config))
        _safe("Theme video shape", lambda: check_theme_video_shape(config))
        videos = _VideoScan(config)
        _safe("Black videos", lambda: check_black_videos(config, videos))
        _safe("Video formats", lambda: check_video_formats(config, videos))
        _safe("Silent videos", lambda: check_silent_videos(config, videos))
        _safe("Match cache", lambda: check_match_cache(config, fix, report.fixes_applied))
        _safe("Global Emulators.ini", lambda: check_global_emulators(config, fix, report.fixes_applied))
        _safe("RocketLauncher settings", lambda: check_rocketlauncher_settings(config))
        _safe("ScummVM game list", lambda: check_scummvm_game_list(config))
        _safe("Games.ini sections", lambda: check_games_ini_sections(config))
        _safe("Lightguns", lambda: check_lightguns(config))
        _safe("Emulator ROM folders", lambda: check_emulator_rom_paths(config))
        _safe("Daphne keys", lambda: check_daphne_keys(config))
        _safe("Vectrex overlays", lambda: check_vectrex_overlays(config))
        _safe("Pause menu", lambda: check_pause_menu(config))
        _safe("User Functions", lambda: check_user_functions(config))
        _safe("Coin/Start", lambda: check_coin_start(config))
        _safe("MAME key maps", lambda: check_mame_key_maps(config))
        _safe("MAME driving keys", lambda: check_mame_driving_keys(config))
        _safe("RetroArch cores and hotkeys", lambda: check_retroarch_cores_hotkeys(config))
        _safe("Keymapper hotkeys", lambda: check_keymapper_hotkeys(config))
        _safe("Keymapper profiles", lambda: check_keymapper_profiles(config))
        _safe("Future Pinball scripting", lambda: check_future_pinball_typelib(config))
        _safe("DOSBox game configs", lambda: check_dosbox_game_configs(config))
        _safe("Bezel window size", lambda: check_bezel_window(config))
        _safe("Games unpacked at start", lambda: check_unpack_at_start(config))
        _safe("EZ Flasher", lambda: check_ez_flasher(config))
        _safe("LEDBlinky", lambda: check_ledblinky(config))
        _safe("LED coverage", lambda: check_led_coverage(config))
        _safe("ServoStik", lambda: check_servostik(config))
        _safe("Intro video", lambda: check_intro_video(config))
        _safe("SpinDoctor helpers", lambda: check_refresh_helpers(config))
        _safe("Idle tour", lambda: check_idle_tour(config))
        _safe("Orphan media", lambda: check_orphan_media(config))
        _safe("Media file contents", lambda: check_media_file_contents(config, videos))
        _safe("Metadata APIs", lambda: check_api_creds(config))
        _safe("Media folders", lambda: check_media_skeletons(config, fix, report.fixes_applied))
    return report
