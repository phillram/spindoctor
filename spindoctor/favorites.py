"""Cross-system favorites — manage and generate the synthetic system.

A "favorite" is a (source_system, rom_name) pair stored in
``~/.spindoctor/favorites.json``. ``rebuild`` regenerates a synthetic
HyperSpin system (default name: ``Favorites``) from that store, mirroring
each game's media via :mod:`spindoctor.medialink` and writing per-game
PCLauncher INIs that delegate launching back to the original system via
RocketLauncher's ``RLaunch.exe`` helper.

``add_favorite`` / ``remove_favorite`` also edit a wheel's own HyperSpin
list, ``Databases/<System>/favorites.txt`` (the Favorites button inside
that wheel), which every ``sync`` / ``rebuild`` imports into the store. What
came from there leaves again once HyperSpin no longer marks it.

The ``add``/``remove``/``list``/``sync``/``rebuild`` operations are also
exposed as a standalone CLI so ``python -m spindoctor.favorites rebuild``
or the installed ``spindoctor-fav`` console script can run on system
startup or be wired into HyperSpin's Tools menu without depending on the
full SpinDoctor command surface.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import warnings
from collections import defaultdict
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from html import unescape
from pathlib import Path
from typing import Any, Iterable, NamedTuple, Optional

from . import __app_name__, __version__, one_launch
from .config import (
    CONFIG_DIR, Config, ConfigUnreadableError, keep_unreadable_copy, load_config, parse_json,
)
from .database import GameEntry, HyperspinDatabase, load_database
from ._errors import humanize_oserror
from ._text import read_windows_text, read_windows_text_with_encoding
from ._utils import atomic_write_bytes, win_safe_folder
from ._wheels import mark_synthetic, print_ledblinky_refresh, synthetic_names, validate_target
from .medialink import MirrorSourceIndex, LinkMode, apply_plan, plan_mirror, remove_target, _read_hs_video_dir, prune_mirrored_media
from .rocketlauncher import (
    ensure_rl_game_exe,
    generate_synthetic_system_ini,
    add_missing_wheel_click,
    turn_off_wheel_statistics,
    install_bundled_system_assets,
    write_hyperspin_system_ini,
    write_pclauncher_system_ini,
)


FAVORITES_FILE = CONFIG_DIR / "favorites.json"
DEFAULT_FAV_SYSTEM = "Favorites"


@dataclass
class FavoriteEntry:
    system: str        # source system (e.g. "Super Nintendo")
    rom_name: str      # source DB key / file stem
    display_name: str  # what HyperSpin shows on the wheel
    added: str         # ISO 8601 timestamp


# The HyperSpin lists a favorite can be marked in, as ``marked_in`` names them.
IN_DATABASE = "database"
IN_INI = "_Favorites.ini"
IN_TXT = "favorites.txt"


@dataclass
class FavoriteStore:
    entries: list[FavoriteEntry] = field(default_factory=list)
    target_system: str = DEFAULT_FAV_SYSTEM
    # Game key -> the HyperSpin lists that last marked it, or () when it was added
    # to the Favorites wheel only. A game without a key was saved before this was
    # kept. It isn't a field of FavoriteEntry because a SpinDoctor that doesn't
    # know a favorite's field refuses the whole file.
    marked_in: dict[tuple[str, str], tuple[str, ...]] = field(default_factory=dict)

    def find(self, system: str, rom_name: str) -> Optional[FavoriteEntry]:
        """The entry for the game: one spelled the same, else in any capitals."""
        same = [e for e in self.entries
                if e.system == system and e.rom_name.casefold() == rom_name.casefold()]
        return next((e for e in same if e.rom_name == rom_name), same[0] if same else None)


def _key(system: str, rom_name: str) -> tuple[str, str]:
    """A game in any capitals: HyperSpin's lists may spell it unlike the database."""
    return system, rom_name.casefold()


# ─── persistence ──────────────────────────────────────────────────────────────

class FavoritesUnreadableError(ConfigUnreadableError):
    """``favorites.json`` holds favorites that can't be read: it isn't written
    over, and no wheel is built without them."""


def _parse_store(raw: bytes) -> FavoriteStore:
    """Raises ``ValueError`` saying where *raw* goes wrong."""
    if not raw.strip(b"\0\r\n\t "):
        raise ValueError("it is empty")
    data = parse_json(raw)
    saved = data.get("entries") if isinstance(data, dict) else ""
    if saved is None and set(data) <= {"entries", "target_system", "marked_in"}:     # else it may be misspelled
        saved = []
    if not isinstance(saved, list):
        raise ValueError('it has no "entries" list')
    target = data.get("target_system", DEFAULT_FAV_SYSTEM)
    if not isinstance(target, str) or not target.strip():
        raise ValueError('"target_system" isn\'t a wheel name')
    known = FavoriteEntry.__dataclass_fields__
    entries = []
    for number, entry in enumerate(saved, 1):
        if not isinstance(entry, dict):
            raise ValueError(f"favorite {number} isn't inside one pair of {{ }}")
        if entry.get("display_name") is None:
            entry["display_name"] = entry.get("rom_name")
        for name in known:
            if not isinstance(entry.get(name), str):
                raise ValueError(f'favorite {number}: "{name}" is missing or isn\'t text')
        for name in entry:
            if name not in known:
                raise ValueError(f'favorite {number}: SpinDoctor doesn\'t know "{name}"')
        entries.append(FavoriteEntry(**entry))
    return FavoriteStore(entries=entries, target_system=target,
                         marked_in=_parse_marked_in(data.get("marked_in")))


def _parse_marked_in(saved: Any) -> dict[tuple[str, str], tuple[str, ...]]:
    """Leaves out what it can't read: a favorite of unknown origin is never taken off."""
    found = {}
    for item in saved if isinstance(saved, list) else ():
        if not isinstance(item, dict):
            continue
        system, rom, lists = (item.get(name) for name in ("system", "rom_name", "lists"))
        if (isinstance(system, str) and isinstance(rom, str) and isinstance(lists, list)
                and all(isinstance(name, str) for name in lists)):
            found[_key(system, rom)] = tuple(lists)
    return found


def favorites_problem(path: Path) -> str:
    """What is wrong with *path* and where; "" when it is fine or not there."""
    try:
        _parse_store(path.read_bytes())
    except FileNotFoundError:
        return ""
    except ValueError as exc:
        return str(exc)
    return ""


def _describe_problem(path: Path, problem: str) -> str:
    return (f"{path.name} is unreadable ({problem}), so your favorites were left as they are. "
            f"To go on, fix {path} in a text editor, or delete it: the list then starts empty, and "
            "a rebuild adds the favorites marked in HyperSpin.")


def load_store(path: Path = FAVORITES_FILE) -> FavoriteStore:
    """The saved favorites; none when there is no file yet.

    Raises :class:`FavoritesUnreadableError` for a file that can't be read, as
    an empty store in its place would empty the Favorites wheel.
    """
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return FavoriteStore()
    except OSError as exc:
        raise FavoritesUnreadableError(
            humanize_oserror(exc, action=f"read {path.name}")) from exc
    try:
        return _parse_store(raw)
    except ValueError as exc:
        raise FavoritesUnreadableError(
            _describe_problem(path, str(exc)) + keep_unreadable_copy(path, raw)) from exc


def save_store(store: FavoriteStore, path: Path = FAVORITES_FILE,
               tmp_dir: Optional[Path] = None) -> None:
    """Persist *store* to *path* using an atomic temp-file + rename.

    *tmp_dir* is the scratch directory for the temp file
    (``config.effective_atomic_tmp_dir``).  Pass ``None`` to use
    ``path.parent`` (the original default).
    :func:`~spindoctor.database.resolve_atomic_tmp_dir` handles the
    same-filesystem check so a cross-drive directory is silently ignored.

    Raises :class:`FavoritesUnreadableError` when the file holds something that
    can't be read: its favorites would be lost.
    """
    try:
        problem = favorites_problem(path)
    except OSError:
        problem = ""  # in use or not allowed: the save says so, if it still is
    if problem:
        raise FavoritesUnreadableError(_describe_problem(path, problem))
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "target_system": store.target_system,
        "entries": [asdict(e) for e in store.entries],
    }
    origins = [{"system": e.system, "rom_name": e.rom_name, "lists": list(store.marked_in[key])}
               for e in store.entries if (key := _key(e.system, e.rom_name)) in store.marked_in]
    if origins:
        payload["marked_in"] = origins
    data = json.dumps(payload, indent=2).encode("utf-8")
    atomic_write_bytes(path, data, tmp_dir)


# ─── CRUD ────────────────────────────────────────────────────────────────────

def add(store: FavoriteStore, system: str, rom_name: str,
        display_name: Optional[str] = None) -> bool:
    if store.find(system, rom_name):
        return False
    store.entries.append(_new_favorite(system, rom_name, display_name))
    return True


def _new_favorite(system: str, rom_name: str,
                  display_name: Optional[str] = None) -> FavoriteEntry:
    return FavoriteEntry(
        system=system,
        rom_name=rom_name,
        display_name=display_name or rom_name,
        added=datetime.now().isoformat(timespec="seconds"),
    )


def remove(store: FavoriteStore, system: str, rom_name: str) -> bool:
    existing = store.find(system, rom_name)
    if not existing:
        return False
    store.entries.remove(existing)
    store.marked_in.pop(_key(system, rom_name), None)
    return True


@dataclass
class ClearFavoritesSummary:
    """Result of :func:`clear_favorites`."""
    entries_cleared: int = 0
    store_path: Optional[Path] = None
    wheel: "Optional[Any]" = None   # ClearWheelSummary, imported lazily


def clear_favorites(
    store: "FavoriteStore",
    config: Config,
    *,
    path: "Optional[Path]" = None,
    dry_run: bool = True,
) -> ClearFavoritesSummary:
    """Empty the favorites store and tear down the synthetic Favorites wheel.

    When *dry_run* is ``True`` (the default) nothing is changed; the
    returned summary shows what *would* be removed.

    When *dry_run* is ``False``:
      1. The favorites store is saved empty to *path* (defaults to
         :data:`FAVORITES_FILE` resolved at call time).
      2. All on-disk wheel artifacts (database XML, media files, PCLauncher
         INIs) are deleted via :func:`spindoctor.recent.clear_wheel_artifacts`.
    """
    from .recent import clear_wheel_artifacts

    # Resolve default at call time so monkeypatching FAVORITES_FILE in tests works.
    resolved_path = path if path is not None else FAVORITES_FILE

    n = len(store.entries)
    target_system = store.target_system

    wheel_summary = clear_wheel_artifacts(
        config, target_system, dry_run=dry_run,
    )

    if not dry_run:
        # Overwrite store with an empty one (preserve target_system name).
        empty = FavoriteStore(entries=[], target_system=target_system)
        save_store(empty, resolved_path, tmp_dir=config.effective_atomic_tmp_dir)

    summary = ClearFavoritesSummary(
        entries_cleared=n,
        store_path=resolved_path,
        wheel=wheel_summary,
    )
    return summary


class SyncResult(NamedTuple):
    """What :func:`sync_native` changed in the store, and what it saw."""
    added: int
    warnings: list[str]         # systems and lists that couldn't be read
    notes: list[str]            # where favorites were found, or not
    new: list[FavoriteEntry]
    left: list[tuple[FavoriteEntry, tuple[str, ...]]]   # with the lists it is gone from
    kept: list[str]             # favorites that stay because of a doubt, and the doubt
    learned: bool               # the store knows more about where favorites come from
    marked: set[tuple[str, str]]    # the games HyperSpin marks now

    @property
    def changed(self) -> bool:
        return bool(self.new or self.left or self.learned)


_FAVORITE_MARK_RE = re.compile(r'favorite\s*=\s*["\']1["\']')


def _plural(count: int, one: str = "favorite") -> str:
    return f"{count} {one}{'' if count == 1 else 's'}"


def _some_names(entries: list[FavoriteEntry], most: int = 5) -> str:
    """``Tetris, Mario, and 3 more``, by title."""
    names = [e.display_name or e.rom_name for e in entries]
    if len(names) > most + 1:
        names = names[:most] + [f"{len(names) - most} more"]
    if len(names) < 3:
        return " and ".join(names)
    return ", ".join(names[:-1]) + f", and {names[-1]}"


def _database_doubt(db: Optional[HyperspinDatabase]) -> str:
    """Why *db* can't tell which games its wheel has, or ""."""
    if db is None:
        return "can't be read"
    if db.games():
        return ""
    return "lists no games" if db.xml_path.exists() else "is missing"


def _lists_game(db: HyperspinDatabase, rom_name: str) -> bool:
    folded = rom_name.casefold()
    return db.get(rom_name) is not None or any(name.casefold() == folded for name in db.games())


def sync_native(
    store: FavoriteStore,
    config: Config,
    *,
    progress_cb: "Optional[Any]" = None,
    log_cb: "Optional[Any]" = None,
    verbose: bool = False,
    src_cache: Optional[dict[str, Optional[HyperspinDatabase]]] = None,
) -> SyncResult:
    """Bring the cross-system store in line with HyperSpin's per-system favorites.

    Checks three lists per system, in order:

    1. ``<game favorite="1"/>`` attributes in the system's database XML.
    2. ``<databases_dir>/<System>/<System>_Favorites.ini`` — the INI format
       written by some HyperSpin / RocketLauncher builds (one ROM per line,
       optional ``[section]`` header).
    3. ``<databases_dir>/<System>/favorites.txt`` — the plain-text format
       written by other RocketLauncher builds (one ROM per line, no headers).
       The search is case-insensitive so ``Favorites.txt`` also matches.

    A game marked in any of them is added. One that an earlier sync found there
    leaves the store once none marks it, unless there is a doubt: its system's
    database, or a list it was in, is missing, unreadable, or names nothing now
    (an unplugged drive and a replaced file look like that), or the game itself
    is gone. Favorites added only to the Favorites wheel, and those whose origin
    isn't known, always stay. :func:`save_synced` saves the result.

    *progress_cb*, when supplied, is called as ``progress_cb(index, total,
    system_name)`` before each system is scanned (1-based *index*) so a
    caller can render a live counter.  *log_cb*, when supplied, receives a
    string for each per-system detail line; detail lines are only produced
    when *verbose* is true.

    The XML database is **not** parsed unless a fast text scan first finds a
    ``favorite="1"`` marker, a favorites file (ini / txt) is present, or the
    store has favorites of the system — so consoles with no favorites cost a
    few ``stat`` calls instead of a full XML parse.
    """
    saved: dict[str, list[FavoriteEntry]] = defaultdict(list)
    for entry in store.entries:
        saved[entry.system].append(entry)
    seen = {_key(e.system, e.rom_name) for e in store.entries}

    new: list[FavoriteEntry] = []
    left: list[tuple[FavoriteEntry, tuple[str, ...]]] = []
    kept: list[str] = []
    marked: set[tuple[str, str]] = set()
    origins_before = dict(store.marked_in)
    warnings: list[str] = []
    notes: list[str] = []

    def _result() -> SyncResult:
        return SyncResult(len(new), warnings, notes, new, left, kept,
                          store.marked_in != origins_before, marked)

    db_root = config.databases_dir
    if not db_root.exists():
        notes.append(
            f"databases_dir does not exist: {db_root} — "
            "check that hyperspin_dir is configured correctly."
        )
        return _result()

    from .config import get_systems
    systems = [s for s in get_systems(config) if s != store.target_system]
    # A wheel SpinDoctor builds has its games' entries as they are on their own
    # wheels, marks included. Those are no favorites of its own.
    built = {name.casefold() for name in synthetic_names(config)}
    total = len(systems)
    ini_found: list[str] = []       # systems with <System>_Favorites.ini
    txt_found: list[str] = []       # systems with favorites.txt
    xml_favorites_found = 0

    def _emit(msg: str) -> None:
        if verbose and log_cb is not None:
            log_cb(msg)

    for index, sys_name in enumerate(systems, 1):
        if progress_cb is not None:
            progress_cb(index, total, sys_name)

        sys_dir = db_root / sys_name
        ini = sys_dir / f"{sys_name}_Favorites.ini"
        has_ini = ini.exists()
        txt_path = _find_favorites_txt(sys_dir)
        has_txt = txt_path is not None
        mine = saved.pop(sys_name, [])

        # Fast text pre-scan: skip the (expensive) XML parse unless the raw
        # file actually contains a favorite="1" marker.
        xml = sys_dir / f"{sys_name}.xml"
        xml_has_fav = False
        if sys_name.casefold() not in built and xml.is_file():
            try:
                xml_has_fav = bool(_FAVORITE_MARK_RE.search(_read_text_robust(xml)))
            except OSError as exc:
                warnings.append(
                    f"sync: could not read {xml.name}: {type(exc).__name__}: {exc}"
                )

        if not (xml_has_fav or has_ini or has_txt or mine):
            _emit(f"  {sys_name}: no favorites")
            continue

        # The database is needed for the XML flags, for the titles of the ROMs
        # in the ini/txt lists, and to tell which saved favorites still exist.
        try:
            db = _safe_load(sys_name, config, src_cache)
        except (ValueError, OSError) as exc:
            db = None
            warnings.append(f"sync: skipped {sys_name} — {type(exc).__name__}: {exc}")
        else:
            if db is None:
                warnings.append(f"sync: skipped {sys_name} — database could not be loaded")
        if db is None:
            kept.extend(_kept_for_database(sys_name, mine, db))
            continue

        before = len(new)
        # Each list that names a game now, and for the others what is wrong.
        names: dict[str, set[str]] = {}
        doubts: dict[str, str] = {}

        def _take(which: str, games: list[tuple[str, str]], doubt: str) -> None:
            if not games:
                doubts[which] = doubt
                return
            names[which] = {rom.casefold() for rom, _title in games}
            for rom, title in games:
                key = _key(sys_name, rom)
                if key in seen:
                    continue
                seen.add(key)
                new.append(_new_favorite(sys_name, rom, title))
                store.entries.append(new[-1])

        def _titled(roms: list[str]) -> list[tuple[str, str]]:
            found = [(_game_in_any_case(db, rom), rom) for rom in roms]
            return [(game.name, game.description) if game else (rom, rom) for game, rom in found]

        # ── 1. XML database favorite="1" attributes ───────────────────────────
        # HyperSpin stores the flag as a ``favorite="1"`` attribute, which the
        # loader keeps in ``extra_attrs`` (not a modeled field).
        flagged = [(game.name, game.description) for game in db.games().values()
                   if game.extra_attrs.get("favorite", "") == "1"] if xml_has_fav else []
        _take(IN_DATABASE, flagged, "no game in its database is marked")
        xml_favorites_found += len(new) - before

        # ── 2. <System>_Favorites.ini ─────────────────────────────────────────
        doubt = f"{ini.name} is missing"
        ini_roms: list[str] = []
        if has_ini:
            ini_found.append(sys_name)
            doubt = f"{ini.name} is empty"
            try:
                text = _read_text_robust(ini)
            except OSError as exc:
                warnings.append(
                    f"sync: could not read {ini.name}: {type(exc).__name__}: {exc}"
                )
                text, doubt = "", f"{ini.name} can't be read"
            ini_roms = [rom for line in text.splitlines()
                        if (rom := line.strip()) and not rom.startswith((";", "["))]
            if not ini_roms:
                warnings.append(
                    f"sync: {sys_name}_Favorites.ini exists but contained "
                    f"0 parseable ROM names — file may be empty or use an "
                    f"unexpected format."
                )
        _take(IN_INI, _titled(ini_roms), doubt)

        # ── 3. favorites.txt (case-insensitive) ───────────────────────────────
        doubt = "favorites.txt is missing"
        txt_roms: list[str] = []
        if has_txt:
            txt_found.append(sys_name)
            doubt = f"{txt_path.name} is empty"
            try:
                text = _read_text_robust(txt_path)
            except OSError as exc:
                warnings.append(
                    f"sync: could not read {txt_path.name} for {sys_name}: "
                    f"{type(exc).__name__}: {exc}"
                )
                text, doubt = "", f"{txt_path.name} can't be read"
            txt_roms = _parse_favorites_txt(text)
            if not txt_roms:
                warnings.append(
                    f"sync: {sys_name}/{txt_path.name} exists but contained "
                    f"0 parseable ROM names — file may be empty."
                )
        _take(IN_TXT, _titled(txt_roms), doubt)

        # ── 4. what HyperSpin no longer marks ─────────────────────────────────
        gone_from: dict[tuple[str, str], tuple[str, ...]] = {}
        unsure: dict[str, list[FavoriteEntry]] = defaultdict(list)
        for entry in mine + new[before:]:
            key = _key(sys_name, entry.rom_name)
            origin = store.marked_in.get(key)
            lists = tuple(which for which, roms in names.items() if key[1] in roms)
            if lists:
                marked.add(key)
                if origin != ():
                    store.marked_in[key] = lists
            elif origin and not _database_doubt(db) and _lists_game(db, entry.rom_name):
                why = next((doubts.get(which, f"SpinDoctor doesn't know the list {which}")
                            for which in origin if which not in names), "")
                if why:
                    unsure[why].append(entry)
                else:
                    gone_from[key] = origin
        for entry in mine:
            if (origin := gone_from.get(_key(sys_name, entry.rom_name))) is not None:
                store.entries.remove(entry)
                store.marked_in.pop(_key(sys_name, entry.rom_name), None)
                left.append((entry, origin))
        for why, entries in unsure.items():
            one = len(entries) == 1
            kept.append(
                f"{sys_name}: {_some_names(entries)} {'stays' if one else 'stay'} on the Favorites wheel. "
                f"HyperSpin doesn't mark {'it' if one else 'them'} now, but {why}, so SpinDoctor can't "
                f"tell whether you took {'it' if one else 'them'} off. If you did, remove "
                f"{'it' if one else 'them'} with 'fav remove', or on the Custom Wheels page."
            )
        kept.extend(_kept_for_database(sys_name, mine, db))

        _emit(f"  {sys_name}: +{len(new) - before} new favorite(s)")

    for sys_name, entries in saved.items():
        if sys_name.casefold() not in built:
            kept.append(f"{sys_name}: its folder in {db_root.name} is missing, so its "
                        f"{_plural(len(entries))} {'stays' if len(entries) == 1 else 'stay'} as before.")

    # ── Diagnostic notes ──────────────────────────────────────────────────────
    if xml_favorites_found:
        notes.append(
            f"Found {xml_favorites_found} favorite flag(s) set in XML databases."
        )
    if ini_found:
        notes.append(
            f"Found <System>_Favorites.ini for {len(ini_found)} system(s): "
            f"{', '.join(ini_found)}"
        )
    if txt_found:
        notes.append(
            f"Found favorites.txt for {len(txt_found)} system(s): "
            f"{', '.join(txt_found)}"
        )

    if not marked and not ini_found and not txt_found:
        notes.append(
            f"No favorites found after checking {len(systems)} system(s) "
            f"in {db_root}.\n"
            f"SpinDoctor searches each system folder for:\n"
            f"  • <game favorite=\"1\"/> in the database XML\n"
            f"  • <System>_Favorites.ini  (HyperSpin F-key format)\n"
            f"  • favorites.txt  (RocketLauncher plain-text format)\n"
            f"If favorites appear in HyperSpin but not here, those files may\n"
            f"live in a different directory.  Your configured databases_dir is:\n"
            f"  {db_root}"
        )

    return _result()


def _kept_for_database(system: str, entries: list[FavoriteEntry],
                       db: Optional[HyperspinDatabase]) -> list[str]:
    why = _database_doubt(db)
    if not why or not entries:
        return []
    return [f"{system}: its database {why}, so its {_plural(len(entries))} "
            f"{'stays' if len(entries) == 1 else 'stay'} as before."]


def save_synced(store: FavoriteStore, config: Config, result: SyncResult) -> tuple[SyncResult, list[str]]:
    """Save what :func:`sync_native` changed, with a copy of the list as it was
    when favorites left it. Without that copy, they stay.

    Returns what was saved, and lines to print."""
    from .startup_script import backup

    lines: list[str] = []
    if result.left:
        try:
            # The list is the only record of these games, so the copy is made
            # even with backup_before_modify off.
            copy = backup(FAVORITES_FILE, replace(config, backup_before_modify=True))
        except OSError as exc:
            for entry, origin in result.left:
                store.entries.append(entry)
                store.marked_in[_key(entry.system, entry.rom_name)] = origin
            lines.append(f"No favorites were taken off: the list couldn't be copied first ({exc}).")
            result = result._replace(left=[])
        else:
            if copy is not None:
                lines.append(f"The list as it was is in {copy}")
    if result.changed:
        save_store(store, tmp_dir=config.effective_atomic_tmp_dir)
    return result, lines


def sync_lines(result: SyncResult, *, applied: bool) -> list[tuple[str, str]]:
    """Report lines for a CLI, as :func:`change_lines`: what came and left, and what stays in doubt."""
    lines = [("+", f"{e.system}: {e.rom_name}") for e in result.new]
    for entry, origin in result.left:
        where = " or ".join({
            IN_DATABASE: "its database", IN_INI: f"{entry.system}_Favorites.ini",
        }.get(name, name) for name in origin)
        lines.append(("-", f"{entry.system}: {entry.rom_name} {'left' if applied else 'would leave'} "
                           f"the Favorites wheel: HyperSpin no longer marks it in {where}"))
    lines.extend(("note", text) for text in result.kept)
    return lines


# ─── synthetic system rebuild ────────────────────────────────────────────────

def _one_per_game(
    entries: Iterable[FavoriteEntry], config: Config,
    src_cache: Optional[dict[str, Optional[HyperspinDatabase]]],
) -> list[FavoriteEntry]:
    """*entries* with each game once: older lists can hold one game in two
    spellings that differ in capitals. The database's spelling stays."""
    games: dict[tuple[str, str], FavoriteEntry] = {}
    for e in entries:
        key = (e.system, e.rom_name.casefold())
        if key in games:
            db = _safe_load(e.system, config, src_cache)
            if db is None or db.get(e.rom_name) is None:
                continue
        games[key] = e
    return list(games.values())


def gone_favorites(
    entries: Iterable[FavoriteEntry], config: Config,
    src_cache: Optional[dict[str, Optional[HyperspinDatabase]]] = None,
) -> list[FavoriteEntry]:
    """The *entries* whose game is no longer in its system's database. None of a
    system whose database is missing, unreadable, or empty: it can't tell."""
    if not config.hyperspin_dir:
        return []
    cache = {} if src_cache is None else src_cache
    gone = []
    for entry in entries:
        db = _safe_load(entry.system, config, cache)
        if not _database_doubt(db) and not _lists_game(db, entry.rom_name):
            gone.append(entry)
    return gone


def gone_lines(gone: list[FavoriteEntry], *, applied: bool) -> list[str]:
    """What to print about a rebuild's ``gone`` favorites."""
    return [f"{e.system}: {e.rom_name} {'is' if applied else 'would be'} left off the wheel: the game is gone "
            f"from the {e.system} database. It stays in your favorites, and is back when the game is."
            for e in gone]


class FavoriteRow(NamedTuple):
    """A favorite as HyperSpin and SpinDoctor have it now, for a list."""
    system: str
    rom_name: str
    display_name: str
    in_hyperspin: bool      # marked in its own wheel
    on_wheel: str           # one of the ROW_ states


ROW_ON = "on"               # on the Favorites wheel, or at its next refresh
ROW_JOINS = "joins"         # HyperSpin marks it; the next refresh adds it
ROW_LEAVES = "leaves"       # HyperSpin no longer marks it; the next refresh takes it off
ROW_GONE = "gone"           # left off the wheel while its system doesn't have the game


def favorite_rows(store: FavoriteStore, config: Config) -> tuple[list[FavoriteRow], SyncResult]:
    """Every favorite with its state, by title, and the sync they come from.
    Saves nothing, and leaves *store* as it is."""
    cache: dict[str, Optional[HyperspinDatabase]] = {}
    after = FavoriteStore(list(store.entries), store.target_system, dict(store.marked_in))
    result = sync_native(after, config, src_cache=cache)
    entries = _one_per_game(store.entries + result.new, config, cache)
    states = {_key(e.system, e.rom_name): ROW_GONE for e in gone_favorites(entries, config, cache)}
    for entry in result.new:
        states.setdefault(_key(entry.system, entry.rom_name), ROW_JOINS)
    for entry, _origin in result.left:
        states[_key(entry.system, entry.rom_name)] = ROW_LEAVES
    return [FavoriteRow(e.system, e.rom_name, e.display_name, _key(e.system, e.rom_name) in result.marked,
                        states.get(_key(e.system, e.rom_name), ROW_ON))
            for e in _sorted_entries(entries)], result


def _sorted_entries(entries: Iterable[FavoriteEntry]) -> list[FavoriteEntry]:
    """Order favorites alphabetically by display title (case-insensitive).

    Falls back to ``rom_name`` so legacy stores written before
    ``display_name`` was always populated still order sensibly.
    """
    return sorted(
        entries,
        key=lambda e: (e.display_name or e.rom_name).casefold(),
    )


def _resolve_target_names(entries: Iterable[FavoriteEntry]) -> dict[str, str]:
    """Compute a unique HyperSpin entry name for each favorite.

    Same rom_name across two systems collides on disk (Media uses the
    name as the filename stem) so the loser gets ``" ({system})"``
    appended to disambiguate.
    """
    counts: dict[str, int] = defaultdict(int)
    for e in entries:
        counts[e.rom_name] += 1
    used: set[str] = set()
    out: dict[str, str] = {}
    for e in entries:
        candidate = e.rom_name if counts[e.rom_name] == 1 else f"{e.rom_name} ({e.system})"
        # Media, launcher and theme folder names are Windows-safe and case-insensitive.
        n = 2
        base = candidate
        while win_safe_folder(candidate).casefold() in used:
            candidate = f"{base} #{n}"
            n += 1
        used.add(win_safe_folder(candidate).casefold())
        out[f"{e.system}::{e.rom_name}"] = candidate
    return out


def _generate_pclauncher_ini(
    rocketlauncher_dir: Path,
    target_system: str,
    target_name: str,
    source_system: str,
    source_rom: str,
) -> Path:
    """Write a PCLauncher INI that defers launch back to the source system.

    Invokes ``RocketLauncher.exe -p HyperSpin`` with the source system and
    ROM so the original emulator config (keymaps, overlays, save paths) is
    reused — SpinDoctor doesn't need to know which emulator any system uses.

    Uses ``[Settings]`` format (not ``[exe info]``) so PCLauncher does not
    require a ``fadetitle`` or monitored process.  RocketLauncher handles the
    HyperSpin fade/unfade itself when launched with ``-p HyperSpin``, making
    PCLauncher's window-monitoring unnecessary and avoiding the "PCLauncher
    does not know what exe / FadeTitle to watch for" error that ``[exe info]``
    produces when those fields are left blank.
    """
    from .rocketlauncher import pclauncher_settings_text

    from .media import _win_safe_stem

    module_dir = rocketlauncher_dir / "Modules" / "PCLauncher" / target_system
    module_dir.mkdir(parents=True, exist_ok=True)
    # Sanitize the INI *filename* — a raw name with ':' etc. is an invalid
    # Windows path and would crash the whole rebuild with OSError.  (The launch
    # parameters inside still carry the raw source name.)
    ini = module_dir / f"{_win_safe_stem(target_name)}.ini"
    rl_exe = rocketlauncher_dir / "RocketLauncher.exe"
    contents = pclauncher_settings_text(
        rl_exe,
        parameters=f'-s "{source_system}" -r "{source_rom}" -p HyperSpin',
    )
    ini.write_text(contents, encoding="utf-8")
    return ini


@dataclass
class RebuildSummary:
    target_system: str
    db_path: Optional[Path] = None
    entries: int = 0
    media_linked: int = 0
    media_copied: int = 0
    media_skipped: int = 0
    media_errors: list[str] = field(default_factory=list)
    inis_written: int = 0
    pruned: int = 0
    # Favorites left off the wheel because their system no longer has the game.
    gone: list[FavoriteEntry] = field(default_factory=list)
    system_ini_path: Optional[Path] = None
    # Results from install_bundled_system_assets().
    # Keys: "wheel_art", "background", "music"
    # Values: (Optional[Path], status_str) where status ∈
    #   "installed" | "skipped" | "no_asset" | "dry_run"
    bundled_assets: dict = field(default_factory=dict)


def rebuild(
    store: FavoriteStore,
    config: Config,
    *,
    media_mode: LinkMode = LinkMode.COPY,
    skip_media: bool = False,
    skip_launchers: bool = False,
    dry_run: bool = False,
    verbose: bool = False,
    src_cache: Optional[dict[str, Optional[HyperspinDatabase]]] = None,
) -> RebuildSummary:
    """Regenerate the synthetic system's database, media mirrors, and launchers.

    When ``dry_run`` is true, returns a populated summary describing what
    would be written without touching disk.
    """
    validate_target(config, store.target_system, (e.system for e in store.entries))
    summary = RebuildSummary(target_system=store.target_system)

    if not config.hyperspin_dir:
        return summary

    if src_cache is None:
        src_cache = {}
    sorted_entries = _sorted_entries(_one_per_game(store.entries, config, src_cache))
    summary.gone = gone_favorites(sorted_entries, config, src_cache)
    left_off = {_key(e.system, e.rom_name) for e in summary.gone}
    sorted_entries = [e for e in sorted_entries if _key(e.system, e.rom_name) not in left_off]

    if dry_run:
        # Preview-only: report counts without touching disk.
        target_names = _resolve_target_names(sorted_entries)
        summary.entries = len(target_names)
        summary.inis_written = 0 if skip_launchers else len(target_names)
        if not skip_media:
            summary.media_linked = len(target_names)
        if not skip_launchers and config.rocketlauncher_dir:
            # Show the path that *would* be written so the user can see
            # it's not being skipped because rocketlauncher_dir is unset.
            rl_dir = Path(config.rocketlauncher_dir)
            summary.system_ini_path = rl_dir / "Settings" / f"{store.target_system}.ini"
        hs_dir = Path(config.hyperspin_dir)
        summary.bundled_assets = install_bundled_system_assets(
            hs_dir, store.target_system, dry_run=True
        )
        return summary

    return _write_synthetic_wheel(
        config, store.target_system, sorted_entries, summary,
        media_mode=media_mode, skip_media=skip_media,
        skip_launchers=skip_launchers, verbose=verbose, src_cache=src_cache,
    )


def _keep_rl_settings_copy(config: Config) -> None:
    """Save a good copy of RocketLauncher.ini, or say that it is damaged.
    Neither ever fails the rebuild."""
    from . import rl_settings

    try:
        problems = rl_settings.keep_good_copy(config)
    except FileNotFoundError:
        return
    except OSError as e:
        print(f"WARNING: no copy of RocketLauncher.ini saved: {e}", file=sys.stderr)
        return
    if problems:
        print("WARNING: RocketLauncher.ini needs attention: " + "; ".join(problems.lines())
              + ". Run: spindoctor rl-settings", file=sys.stderr)


def _write_synthetic_wheel(
    config: Config,
    target_system: str,
    entries: list[FavoriteEntry],
    summary: Any,
    *,
    media_mode: LinkMode,
    skip_media: bool,
    skip_launchers: bool,
    verbose: bool,
    preserve_order: bool = False,
    src_cache: Optional[dict[str, Optional[HyperspinDatabase]]] = None,
    output_dir: Optional[Path] = None,
) -> Any:
    """Write a validated wheel, preserving each caller's ordering policy.

    Source databases and video redirects are cached per build. New media and
    launcher files are written before orphan cleanup so failures do not remove
    files before their replacements are ready. Dry-run and source filtering
    remain with the public builders.

    With *output_dir* the wheel is staged there, laid out like the HyperSpin
    folder: the source databases and media are still read from
    ``config.hyperspin_dir``, nothing is written there, and no launcher is
    written (they live in the RocketLauncher folder). The HyperSpin settings
    INI and the bundled system assets are staged only where the live wheel
    lacks them, so copying the staged folder in never replaces a live file.
    """
    # Where the wheel is written; *config* stays the source of every read.
    out_cfg = replace(config, hyperspin_dir=str(output_dir)) if output_dir else config
    target_names = _resolve_target_names(entries)
    summary.entries = len(target_names)
    n = len(target_names)
    print(
        f"[{target_system}] building wheel — "
        f"{n} entr{'y' if n == 1 else 'ies'}…",
        flush=True,
    )

    # ── 1. Database XML ──────────────────────────────────────────────────────
    print(f"[{target_system}] writing database…", flush=True)
    db_path = out_cfg.databases_dir / target_system / f"{target_system}.xml"
    db = HyperspinDatabase(target_system, db_path, preserve_order=preserve_order)
    db.load()
    existing_targets = set(target_names.values())
    summary.pruned = sum(
        1 for name in db.games() if name not in existing_targets
    )
    # Drop every existing entry so the upserts below dictate XML order —
    # otherwise `_merge_into_tree` would keep surviving games at their
    # prior positions, defeating the requested alphabetical or ranked order.
    db.reset_games()

    # Memoize source DBs so each source system is parsed once, not once
    # per entry drawn from it. Ranked builders pass their pre-validation cache.
    if src_cache is None:
        src_cache = {}
    # HyperSpin sorts a game wheel by <description> whatever the XML order,
    # so a ranked wheel's titles start with their zero-padded place.
    rank_width = max(2, len(str(len(entries))))
    for rank, entry in enumerate(entries, 1):
        target_name = target_names[f"{entry.system}::{entry.rom_name}"]
        source_db = _safe_load(entry.system, config, src_cache)
        source_game = _source_game(source_db, entry.system, entry.rom_name)
        base_desc = entry.display_name or (source_game.description if source_game else entry.rom_name)
        place = f"{rank:0{rank_width}d}. " if preserve_order else ""
        merged = GameEntry(
            name=target_name,
            description=f"{place}{base_desc} ({entry.system})",
            cloneof=source_game.cloneof if source_game else "",
            crc=source_game.crc if source_game else "",
            manufacturer=source_game.manufacturer if source_game else "",
            year=source_game.year if source_game else "",
            genre=source_game.genre if source_game else "",
            rating=source_game.rating if source_game else "",
            players=source_game.players if source_game else "",
            extra_attrs=dict(source_game.extra_attrs) if source_game else {},
            xml_template=source_game.xml_template if source_game else "",
            enabled="Yes",
        )
        db.upsert_game(merged)
    summary.db_path = db.save(backup=False)
    mark_synthetic(out_cfg, target_system)
    print(
        f"[{target_system}] database done — {n} game(s), "
        f"{summary.pruned} pruned.",
        flush=True,
    )

    # ── 2. Media mirror ──────────────────────────────────────────────────────
    if not skip_media:
        print(f"[{target_system}] mirroring media for {n} game(s)…", flush=True)

        # Write new media FIRST so a mid-run failure (disk full, network
        # disconnect) never leaves entries without media that was deleted
        # before the replacement could be written.
        # Per-system video directory overrides (HyperSpin [video defaults] redirect).
        _hs_settings = Path(config.hyperspin_dir) / "Settings" if config.hyperspin_dir else None
        _video_cache: dict[str, Optional[Path]] = {}
        source_index = MirrorSourceIndex(config.media_dir)

        for idx, entry in enumerate(entries, 1):
            if _hs_settings and entry.system not in _video_cache:
                _video_cache[entry.system] = _read_hs_video_dir(_hs_settings, entry.system)
            video_override = _video_cache.get(entry.system) if _hs_settings else None
            target_name = target_names[f"{entry.system}::{entry.rom_name}"]
            plan = plan_mirror(
                config.media_dir, entry.system, target_system,
                entry.rom_name, target_name,
                video_dir_override=video_override,
                refresh=True,
                source_index=source_index,
                target_media_root=out_cfg.media_dir,
            )
            result = apply_plan(plan, mode=media_mode,
                               log_fn=print if verbose else None)
            summary.media_linked += result["linked"]
            summary.media_copied += result["copied"]
            summary.media_skipped += result["skipped"]
            summary.media_errors.extend(result["errors"])
            if idx % 10 == 0 or idx == n:
                print(
                    f"[{target_system}] media {idx}/{n} — "
                    f"linked {summary.media_linked} copied {summary.media_copied} "
                    f"skipped {summary.media_skipped}",
                    flush=True,
                )

        # Drop orphan media AFTER writing so a write failure doesn't
        # permanently delete files that should still exist.
        _target_media = out_cfg.media_dir / target_system
        summary.media_errors.extend(prune_mirrored_media(_target_media, set(target_names.values())))

        print(f"[{target_system}] media done.", flush=True)

    # ── 3. Per-game PCLauncher INIs ──────────────────────────────────────────
    if not skip_launchers and not output_dir and config.rocketlauncher_dir:
        rl_dir = Path(config.rocketlauncher_dir)
        print(f"[{target_system}] writing {n} PCLauncher INI(s)…", flush=True)
        # Write new INIs FIRST (same write-before-delete ordering as media above).
        for entry in entries:
            target_name = target_names[f"{entry.system}::{entry.rom_name}"]
            _generate_pclauncher_ini(
                rl_dir, target_system, target_name,
                entry.system, entry.rom_name,
            )
            summary.inis_written += 1
        # Write the system-level PCLauncher INI that PCLauncher.ahk reads.
        # PCLauncher.ahk reads Modules/PCLauncher/<SystemName>.ini and looks up
        # [<game_name>] sections — it does NOT read the per-game placeholder
        # files in the subdirectory (those are only for RL game discovery).
        pclauncher_entries = [
            (target_names[f"{e.system}::{e.rom_name}"], e.system, e.rom_name)
            for e in entries
        ]
        game_exe = ensure_rl_game_exe(rl_dir)
        write_pclauncher_system_ini(
            target_system, pclauncher_entries, rl_dir,
            rl_exe=game_exe,
            extra_window_titles=config.emulator_window_titles or None,
        )
        summary.system_ini_path = generate_synthetic_system_ini(target_system, rl_dir)
        try:
            if turn_off_wheel_statistics(target_system, rl_dir):
                print(f"[{target_system}] turned RocketLauncher's statistics off for this wheel "
                      "(plays still count under each game's own system).", flush=True)
        except OSError as e:
            summary.media_errors.append(f"RocketLauncher statistics for {target_system}: {e}")
        _keep_rl_settings_copy(config)
        # Remove stale per-game INIs AFTER writing new ones.
        existing_ini_dir = rl_dir / "Modules" / "PCLauncher" / target_system
        if existing_ini_dir.exists():
            from .media import _win_safe_stem
            # INI filenames are sanitized (see _generate_pclauncher_ini), so the
            # keep-set must be sanitized to match — else valid INIs get deleted.
            keep = {_win_safe_stem(v) for v in target_names.values()}
            for ini in existing_ini_dir.iterdir():
                if ini.is_file() and ini.suffix == ".ini" and ini.stem not in keep:
                    try:
                        ini.unlink()
                    except OSError as e:
                        summary.media_errors.append(f"cleanup {ini.name}: {e}")
        print(f"[{target_system}] PCLauncher INIs done.", flush=True)
        summary.media_errors.extend(
            one_launch.update_wheel(target_system, pclauncher_entries, rl_dir))

    # ── 4. HyperSpin system settings INI ────────────────────────────────────
    # HyperSpin requires Settings/<system>.ini to open a sub-wheel.  Without
    # it the wheel reports "Cannot find <system>.ini" on selection.  We only
    # write when the file is absent so user customizations are never clobbered.
    hs_dir = Path(config.hyperspin_dir)
    if not output_dir:
        write_hyperspin_system_ini(target_system, hs_dir)
        try:
            add_missing_wheel_click(target_system, hs_dir)
        except (OSError, UnicodeError) as e:
            summary.media_errors.append(f"wheel click setting: {e}")
    elif not (hs_dir / "Settings" / f"{target_system}.ini").exists():
        write_hyperspin_system_ini(target_system, Path(output_dir))

    # ── 5. Bundled system media (wheel art, background, music) ──────────────
    # Install all package-bundled assets for this synthetic system.
    # Each asset is only written when absent — user files are never clobbered.
    if not output_dir:
        summary.bundled_assets = install_bundled_system_assets(hs_dir, target_system)
    else:
        # Stage only the assets the live wheel lacks ("dry_run": would install).
        live = install_bundled_system_assets(hs_dir, target_system, dry_run=True)
        missing = [key for key, (_path, status) in live.items() if status == "dry_run"]
        live.update(install_bundled_system_assets(Path(output_dir), target_system, only=missing))
        summary.bundled_assets = live
    print(f"[{target_system}] wheel build complete.", flush=True)

    return summary


# ─── native HyperSpin favorites — collect + clear ────────────────────────────

def collect_native_fav_files(
    config: Config,
) -> tuple[list[Path], list[Path], list[Path]]:
    """Scan every non-synthetic system for per-system HyperSpin favorite files.

    Returns ``(ini_files, txt_files, xml_files)`` where:

    * *ini_files* — ``<System>_Favorites.ini`` files found under
      ``<databases_dir>/<System>/``.
    * *txt_files* — ``favorites.txt`` files (case-insensitive).
    * *xml_files* — system XML database files that contain at least one
      ``<game favorite="1"/>`` element.

    Synthetic wheel names (Favorites / Recently Played / Most Played) are
    excluded from the scan.
    """
    import re as _re
    from .config import get_systems
    from .recent import SYNTHETIC_SYSTEM_NAMES

    ini_files: list[Path] = []
    txt_files: list[Path] = []
    xml_files: list[Path] = []

    db_root = config.databases_dir
    if not db_root.is_dir():
        return ini_files, txt_files, xml_files

    for sys_name in get_systems(config):
        if sys_name in SYNTHETIC_SYSTEM_NAMES:
            continue
        sys_dir = db_root / sys_name
        if not sys_dir.is_dir():
            continue

        # 1. <System>_Favorites.ini
        ini = sys_dir / f"{sys_name}_Favorites.ini"
        if ini.is_file():
            ini_files.append(ini)

        # 2. favorites.txt (case-insensitive)
        found_txt = _find_favorites_txt(sys_dir)
        if found_txt is not None:
            txt_files.append(found_txt)

        # 3. XML with favorite="1" attribute — scan raw text (fast, no full parse)
        xml = sys_dir / f"{sys_name}.xml"
        if xml.is_file():
            try:
                raw = read_windows_text(xml)
                if _re.search(r'favorite\s*=\s*["\']1["\']', raw):
                    xml_files.append(xml)
            except OSError:
                pass

    return ini_files, txt_files, xml_files


@dataclass
class ClearNativeFavoritesSummary:
    """Result of :func:`clear_native_favorites`."""
    ini_cleared: int = 0        # _Favorites.ini files deleted
    txt_cleared: int = 0        # favorites.txt files deleted
    xml_cleared: int = 0        # XML files with favorite flags stripped
    xml_games_cleared: int = 0  # total game entries stripped across all XMLs
    backups: list[Path] = field(default_factory=list)  # copies made of the XMLs first
    errors: list[str] = field(default_factory=list)


def clear_native_favorites(
    config: Config,
    *,
    dry_run: bool = True,
) -> ClearNativeFavoritesSummary:
    """Remove per-system HyperSpin favorite markers from disk.

    Three sources are cleared:

    1. ``<System>_Favorites.ini`` files — deleted.
    2. ``favorites.txt`` files — deleted.
    3. ``favorite="1"`` attributes in system XML database files — the
       attribute is stripped from every matching ``<game>`` element using
       a targeted regex substitution; every other byte of the file stays
       (encoding, BOM, newlines).  The file is backed up first when
       ``backup_before_modify`` is on, as the other database writers do.

    When *dry_run* is ``True`` (the default) nothing is modified; the
    returned summary reports what *would* be removed.
    """
    import re as _re
    from .startup_script import backup

    summary = ClearNativeFavoritesSummary()
    ini_files, txt_files, xml_files = collect_native_fav_files(config)

    if not dry_run:
        # 1 + 2. Delete flat files
        for f in ini_files:
            try:
                f.unlink()
                summary.ini_cleared += 1
            except OSError as exc:
                summary.errors.append(f"Could not delete {f.name}: {exc}")

        for f in txt_files:
            try:
                f.unlink()
                summary.txt_cleared += 1
            except OSError as exc:
                summary.errors.append(f"Could not delete {f.name}: {exc}")

        # 3. Strip favorite="1" from XML files in place.
        # Only match value "1" — stripping other values (favorite="0",
        # favorite="false") would silently corrupt third-party attributes.
        _FAV_ATTR_RE = _re.compile(r'\s*favorite\s*=\s*"1"|\s*favorite\s*=\s*\'1\'')
        for xml_path in xml_files:
            try:
                content, encoding = read_windows_text_with_encoding(xml_path)
                matches = len(_re.findall(r'favorite\s*=\s*["\']1["\']', content))
                new_content = _FAV_ATTR_RE.sub("", content)
                if new_content != content:
                    data = new_content.encode(encoding, errors="surrogateescape")
                    saved = backup(xml_path, config)
                    if saved is not None:
                        summary.backups.append(saved)
                    atomic_write_bytes(xml_path, data, config.effective_atomic_tmp_dir)
                    summary.xml_cleared += 1
                    summary.xml_games_cleared += matches
            except (OSError, UnicodeError) as exc:
                summary.errors.append(f"Could not update {xml_path.name}: {exc}")
    else:
        summary.ini_cleared = len(ini_files)
        summary.txt_cleared = len(txt_files)
        summary.xml_cleared = len(xml_files)
        # Count total games marked in XML files (for the dry-run preview)
        _FAV_ATTR_RE = _re.compile(r'favorite\s*=\s*["\']1["\']')
        for xml_path in xml_files:
            try:
                content = read_windows_text(xml_path)
                summary.xml_games_cleared += len(_FAV_ATTR_RE.findall(content))
            except OSError:
                pass

    return summary


_GAME_TAG_RE = re.compile(r"""<game\b(?:[^<>"']|"[^"]*"|'[^']*')*>""")
_NAME_ATTR_RE = re.compile(r"""\sname\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_FAVORITE_ATTR_RE = re.compile(r"""\sfavorite\s*=\s*(?:"([^"]*)"|'([^']*)')""")


def _tag_name(tag: str) -> str:
    found = _NAME_ATTR_RE.search(tag)
    return unescape(found.group(1) or found.group(2) or "") if found else ""


def _is_marked(tag: str) -> bool:
    found = _FAVORITE_ATTR_RE.search(tag)
    return bool(found) and "1" in (found.group(1), found.group(2))


def restore_native_marks(saved: Path, xml_path: Path, config: Config) -> tuple[int, int]:
    """Mark the games *saved*, an earlier copy of a wheel's database, has
    ``favorite="1"`` on. Every other byte of *xml_path* stays, so edits made
    since do too; it is backed up first, as :func:`clear_native_favorites`
    does. Returns ``(games marked, games no longer there)``."""
    from .startup_script import backup

    before = read_windows_text_with_encoding(saved)[0]
    wanted = {_tag_name(tag) for tag in _GAME_TAG_RE.findall(before) if _is_marked(tag)}
    content, encoding = read_windows_text_with_encoding(xml_path)
    there: set[str] = set()
    marked = 0

    def mark(match: "re.Match[str]") -> str:
        nonlocal marked
        tag = match.group(0)
        name = _tag_name(tag)
        if name not in wanted:
            return tag
        there.add(name)
        if _is_marked(tag):
            return tag
        marked += 1
        has = _FAVORITE_ATTR_RE.search(tag)
        if has:
            return tag[:has.start()] + ' favorite="1"' + tag[has.end():]
        end = _NAME_ATTR_RE.search(tag).end()
        return tag[:end] + ' favorite="1"' + tag[end:]

    updated = _GAME_TAG_RE.sub(mark, content)
    if updated != content:
        data = updated.encode(encoding, errors="surrogateescape")
        backup(xml_path, config)
        atomic_write_bytes(xml_path, data, config.effective_atomic_tmp_dir)
    return marked, len(wanted - there)


def restore_favorites_list(saved: Path, path: Path, tmp_dir: Optional[Path]) -> int:
    """Add the names in *saved*, an earlier copy of a wheel's own favorites
    list, that *path* doesn't have any more; returns how many."""
    data, text, encoding = _read_wheel_list(path)
    have = {line.strip().casefold() for line in text.lstrip("﻿").splitlines()}
    names = [name for name in _parse_favorites_txt(_read_text_robust(saved))
             if name.casefold() not in have]
    if names:
        atomic_write_bytes(path, _with_names(path, data, text, encoding, names), tmp_dir)
    return len(names)


def _find_favorites_txt(sys_dir: Path) -> "Optional[Path]":
    """Return the ``favorites.txt`` file in *sys_dir* if one exists.

    The search is **case-insensitive** so both ``favorites.txt`` and
    ``Favorites.txt`` (or any other capitalization) are found correctly
    regardless of the host filesystem's case rules.
    """
    try:
        for p in sys_dir.iterdir():
            if p.is_file() and p.name.lower() == "favorites.txt":
                return p
    except OSError:
        pass
    return None


def _parse_favorites_txt(text: str) -> list[str]:
    """Return ROM names from a plain-text ``favorites.txt`` file.

    The format is one ROM name per line.  Empty lines and lines starting
    with ``#`` or ``;`` are treated as comments and ignored.  Unlike
    ``_Favorites.ini`` there are no section headers.
    """
    roms: list[str] = []
    for line in text.splitlines():
        rom = line.strip()
        if not rom or rom.startswith(";") or rom.startswith("#"):
            continue
        roms.append(rom)
    return roms


def _read_text_robust(path: Path) -> str:
    """Read *path* trying common Windows encodings in order.

    HyperSpin is a Windows application and ``_Favorites.ini`` files are
    sometimes written as UTF-8-with-BOM, UTF-16-LE, or the system ANSI
    code page (Windows-1252 / Latin-1).  Using plain ``utf-8`` silently
    produces the wrong output (or raises) for these files.
    """
    for enc in ("utf-8-sig", "utf-16", "cp1252", "latin-1"):
        try:
            return path.read_text(encoding=enc)
        except (UnicodeDecodeError, UnicodeError):
            continue
    # Last resort: raw bytes with replacement — data may be mangled
    warnings.warn(
        f"Could not decode {path} with any known encoding; "
        "falling back to UTF-8 with replacement characters. "
        "The file may have been saved in an unsupported code page.",
        RuntimeWarning,
        stacklevel=2,
    )
    return path.read_bytes().decode("utf-8", errors="replace")


def _safe_load(
    system_name: str,
    config: Config,
    cache: "Optional[dict[str, Optional[HyperspinDatabase]]]" = None,
) -> Optional[HyperspinDatabase]:
    """Load a source system's database, optionally memoizing the result.

    When *cache* is supplied, each system's parsed database (or the
    ``None`` sentinel recorded for an unreadable one) is reused on
    subsequent calls.  Synthetic-wheel rebuilds pull many favorites from
    the same source system, so without the cache the source XML would be
    re-parsed once per entry — the dominant cost for a large wheel.
    """
    if cache is not None and system_name in cache:
        return cache[system_name]
    try:
        db = load_database(system_name, config.databases_dir)
    except (ValueError, OSError) as exc:
        warnings.warn(
            f"Couldn't load database for '{system_name}': {exc}. "
            "Rebuilt favorite entries for this system will have empty metadata fields.",
            RuntimeWarning,
            stacklevel=2,
        )
        db = None
    if cache is not None:
        cache[system_name] = db
    return db


def _source_game(
    source_db: Optional[HyperspinDatabase], system_name: str, rom_name: str,
) -> Optional[GameEntry]:
    """Return the source entry, or ``None`` when its name is ambiguous."""
    if source_db is None:
        return None
    if rom_name in source_db.duplicate_names:
        warnings.warn(
            f"'{rom_name}' appears more than once in the '{system_name}' database. "
            "Its rebuilt entry will have empty metadata fields.",
            RuntimeWarning,
            stacklevel=2,
        )
        return None
    return _game_in_any_case(source_db, rom_name)


def _game_in_any_case(db: HyperspinDatabase, rom_name: str) -> Optional[GameEntry]:
    """The game with exactly this name, else the only one that differs in capitals."""
    game = db.get(rom_name)
    if game is None:
        folded = rom_name.casefold()
        same = [g for name, g in db.games().items() if name.casefold() == folded]
        if len(same) == 1:
            game = same[0]
    return game


# ─── a wheel's own HyperSpin favorites list ──────────────────────────────────

# Where ``fav add`` / ``fav remove`` put a favorite: the game's own wheel
# (HyperSpin's ``Databases/<System>/favorites.txt``, which the Favorites
# button inside that wheel shows), SpinDoctor's cross-system Favorites wheel
# (``favorites.json``), or both.  Every sync/rebuild imports the wheels' own
# lists into the store, so a game on its own wheel's list also reaches the
# Favorites wheel at the next rebuild.
WHEEL_OWN = "own"
WHEEL_FAVORITES = "favorites"
WHEEL_BOTH = "both"
WHEEL_CHOICES = (WHEEL_OWN, WHEEL_FAVORITES, WHEEL_BOTH)

# One line of a list with its own line break (the last may have none).
_LIST_LINE_RE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+\Z")
# A BOM-less codec for text added after the start of a file.
_APPEND_CODEC = {"utf-8-sig": "utf-8"}


class WheelFavoritesError(ValueError):
    """A wheel's own favorites list can't be changed as asked."""


@dataclass
class FavoriteChange:
    """What :func:`add_favorite` or :func:`remove_favorite` did."""
    system: str
    rom_name: str                      # as the wheel's database spells it
    wheel: str = WHEEL_OWN             # one of WHEEL_CHOICES
    wheel_list: Optional[Path] = None  # the wheel's favorites.txt, if it has one
    wheel_changed: bool = False        # that list was written
    wheel_created: bool = False        # ... and didn't exist before
    unmarked: list[Path] = field(default_factory=list)  # other files whose mark went
    store_changed: bool = False        # the store changed; the caller saves it
    notes: list[str] = field(default_factory=list)


def _is_built_wheel(store: FavoriteStore, system: str) -> bool:
    """True for the wheels SpinDoctor builds (Favorites, Recently/Most Played)."""
    from .recent import SYNTHETIC_SYSTEM_NAMES
    return system in SYNTHETIC_SYSTEM_NAMES or system == store.target_system


def _wheel_dir(config: Config, store: FavoriteStore, system: str) -> Optional[Path]:
    """Return the wheel's database folder, or ``None`` when there is none."""
    if _is_built_wheel(store, system):
        raise WheelFavoritesError(
            f"'{system}' is a wheel SpinDoctor builds; pick the game's own wheel."
        )
    if not config.hyperspin_dir:
        raise WheelFavoritesError("hyperspin_dir is not configured.")
    sys_dir = config.databases_dir / system
    return sys_dir if sys_dir.is_dir() else None


def _wheel_game(
    config: Config, system: str, rom_name: str,
) -> tuple[Optional[HyperspinDatabase], Optional[GameEntry]]:
    """Look *rom_name* up on the wheel: exact name first, then any case."""
    try:
        db = load_database(system, config.databases_dir)
    except (ValueError, OSError):
        return None, None
    return db, _game_in_any_case(db, rom_name)


def _read_wheel_list(path: Path) -> tuple[bytes, str, str]:
    """Return a list's bytes, text and encoding; refuse what won't write back as it was."""
    try:
        data = path.read_bytes()
        text, encoding = read_windows_text_with_encoding(path)
    except UnicodeDecodeError as exc:
        raise WheelFavoritesError(f"{path} can't be read as text ({exc}); left as it is.")
    except OSError as exc:
        raise WheelFavoritesError(f"Couldn't read {path}: {exc}")
    if text.encode(encoding, errors="surrogateescape") != data:
        raise WheelFavoritesError(f"{path} wouldn't be written back as it was; left as it is.")
    return data, text, encoding


def _list_newline(text: str) -> str:
    """The line break a list already uses; CRLF (HyperSpin's) for a new one."""
    for newline in ("\r\n", "\n", "\r"):
        if newline in text:
            return newline
    return "\r\n"


def _add_to_wheel_list(
    sys_dir: Path, name: str, tmp_dir: Optional[Path], dry_run: bool = False,
) -> tuple[Path, bool, bool]:
    """Append *name* to the wheel's favorites.txt, keeping every byte already there.

    Returns ``(path, changed, created)``.  An existing list is found in any
    case (``Favorites.txt``); a new one is ``favorites.txt``, UTF-8 without a
    BOM (plain ASCII, as HyperSpin writes it, for ASCII names).  With
    *dry_run*, nothing is written and the result says what would change.
    """
    path = _find_favorites_txt(sys_dir)
    if path is None:
        path = sys_dir / "favorites.txt"
        if not dry_run:
            atomic_write_bytes(path, (name + "\r\n").encode("utf-8"), tmp_dir)
        return path, True, True
    data, text, encoding = _read_wheel_list(path)
    if name in _parse_favorites_txt(text.lstrip("﻿")):
        return path, False, False
    extended = _with_names(path, data, text, encoding, [name])
    if not dry_run:
        atomic_write_bytes(path, extended, tmp_dir)
    return path, True, False


def _with_names(path: Path, data: bytes, text: str, encoding: str, names: list[str]) -> bytes:
    """A list's *data* with a line for each of *names* added at the end."""
    body = text.lstrip("﻿")
    newline = _list_newline(body)
    added = "".join(name + newline for name in names)
    if body and not body.endswith(("\n", "\r")):
        added = newline + added
    try:
        return data + added.encode(_APPEND_CODEC.get(encoding, encoding))
    except UnicodeEncodeError:
        what = f"'{names[0]}'" if len(names) == 1 else "A name to add"
        raise WheelFavoritesError(
            f"{what} can't be written in {path.name}'s {encoding} encoding; left as it is."
        )


def _remove_from_wheel_list(
    sys_dir: Path, name: str, tmp_dir: Optional[Path], dry_run: bool = False,
) -> tuple[Optional[Path], bool]:
    """Drop every line naming *name* (any case); the other lines stay byte for byte.

    A list left with no names becomes an empty file, as HyperSpin leaves it.
    Returns ``(path, changed)``; *path* is ``None`` when the wheel has no list.
    """
    path = _find_favorites_txt(sys_dir)
    return path, path is not None and _remove_line(path, name, tmp_dir, dry_run)


def _remove_line(path: Path, name: str, tmp_dir: Optional[Path], dry_run: bool) -> bool:
    _data, text, encoding = _read_wheel_list(path)
    bom = "﻿" if text.startswith("﻿") else ""
    lines = _LIST_LINE_RE.findall(text[len(bom):])
    target = name.strip().casefold()
    kept = [line for line in lines if line.strip().casefold() != target]
    if len(kept) == len(lines):
        return False
    rest = "".join(kept)
    payload = (bom + rest).encode(encoding, errors="surrogateescape") if rest.strip() else b""
    if not dry_run:
        atomic_write_bytes(path, payload, tmp_dir)
    return True


def _unmark_in_database(xml_path: Path, name: str, config: Config, dry_run: bool) -> bool:
    """Take ``favorite="1"`` off *name* (any case). Every other byte stays, and
    the file is backed up first, as :func:`clear_native_favorites` does."""
    from .startup_script import backup

    def unmark(match: "re.Match[str]") -> str:
        tag = match.group(0)
        if _tag_name(tag).casefold() != name.casefold() or not _is_marked(tag):
            return tag
        return _FAVORITE_ATTR_RE.sub("", tag, count=1)

    content, encoding = read_windows_text_with_encoding(xml_path)
    updated = _GAME_TAG_RE.sub(unmark, content)
    if updated == content:
        return False
    if not dry_run:
        data = updated.encode(encoding, errors="surrogateescape")
        backup(xml_path, config)
        atomic_write_bytes(xml_path, data, config.effective_atomic_tmp_dir)
    return True


def _other_wheel_marks(
    sys_dir: Path, system: str, db: Optional[HyperspinDatabase],
    game: Optional[GameEntry], name: str,
) -> list[str]:
    """Other HyperSpin favorite marks for *name* that sync imports too."""
    marks: list[str] = []
    ini = sys_dir / f"{system}_Favorites.ini"
    if ini.is_file():
        try:
            text = _read_text_robust(ini)
        except OSError:
            text = ""
        if any(line.strip().casefold() == name.casefold() for line in text.splitlines()):
            marks.append(ini.name)
    if db is not None and game is not None and game.extra_attrs.get("favorite", "") == "1":
        marks.append(f'{db.xml_path.name} (favorite="1")')
    return marks


def add_favorite(
    store: FavoriteStore, config: Config, system: str, rom_name: str, *,
    wheel: str = WHEEL_OWN, display_name: Optional[str] = None, dry_run: bool = False,
) -> FavoriteChange:
    """Make *rom_name* a favorite on its own wheel, the Favorites wheel or both.

    The game's own wheel (*wheel* ``"own"`` or ``"both"``) must list the
    game; its database's spelling of the name is the one written.  The wheel's
    favorites.txt is written here; a changed *store* is left for the caller to
    save.  Raises :class:`WheelFavoritesError` before writing anything when
    the wheel or the game isn't there.  With *dry_run*, the wheel's list is
    left alone and the change says what would happen (the caller shouldn't
    save the store either).
    """
    if wheel not in WHEEL_CHOICES:
        raise ValueError(f"wheel must be one of {WHEEL_CHOICES}, not {wheel!r}")
    change = FavoriteChange(system=system, rom_name=rom_name, wheel=wheel)
    if wheel == WHEEL_OWN and display_name is not None:
        change.notes.append("--display-name is for the Favorites wheel only; "
                            "a wheel's own list holds just the game's name.")
    if wheel != WHEEL_FAVORITES:
        sys_dir = _wheel_dir(config, store, system)
        if sys_dir is None:
            raise WheelFavoritesError(
                f"No '{system}' wheel: {config.databases_dir / system} doesn't exist."
            )
        db, game = _wheel_game(config, system, rom_name)
        if game is None:
            where = db.xml_path.name if db is not None and db.xml_path.exists() else "its database"
            raise WheelFavoritesError(f"'{rom_name}' isn't a game on the {system} wheel ({where}).")
        change.rom_name = game.name
        if display_name is None:
            display_name = game.description or None
        change.wheel_list, change.wheel_changed, change.wheel_created = _add_to_wheel_list(
            sys_dir, game.name, config.effective_atomic_tmp_dir, dry_run,
        )
    if wheel != WHEEL_OWN:
        change.store_changed = add(store, system, change.rom_name, display_name)
        if change.store_changed:
            store.marked_in[_key(system, change.rom_name)] = (IN_TXT,) if wheel == WHEEL_BOTH else ()
    return change


def remove_favorite(
    store: FavoriteStore, config: Config, system: str, rom_name: str, *,
    wheel: str = WHEEL_BOTH, dry_run: bool = False,
) -> FavoriteChange:
    """Take *rom_name* off its own wheel's list, the Favorites wheel or both.

    Its own wheel's other marks (``<System>_Favorites.ini`` and ``favorite="1"``
    in the database) go with the list.  Notes say where a game taken off the
    Favorites wheel alone is still marked, so the next rebuild puts it back.
    A changed *store* is left for the caller to save.  With *dry_run*, the
    wheel's files are left alone and the change says what would happen.
    """
    if wheel not in WHEEL_CHOICES:
        raise ValueError(f"wheel must be one of {WHEEL_CHOICES}, not {wheel!r}")
    change = FavoriteChange(system=system, rom_name=rom_name, wheel=wheel)
    sys_dir: Optional[Path] = None
    if wheel == WHEEL_OWN:
        sys_dir = _wheel_dir(config, store, system)
        if sys_dir is None:
            raise WheelFavoritesError(
                f"No '{system}' wheel: {config.databases_dir / system} doesn't exist."
            )
    elif (config.hyperspin_dir and not _is_built_wheel(store, system)
          and (config.databases_dir / system).is_dir()):
        # Both: a wheel that is gone (or unset) still lets the Favorites
        # wheel entry go.  Favorites only: the folder is read for notes.
        sys_dir = config.databases_dir / system
    db = game = None
    name = rom_name
    if sys_dir is not None:
        db, game = _wheel_game(config, system, rom_name)
        if game is not None:
            name = game.name
    if wheel != WHEEL_FAVORITES and sys_dir is not None:
        change.wheel_list, change.wheel_changed = _remove_from_wheel_list(
            sys_dir, name, config.effective_atomic_tmp_dir, dry_run,
        )
        # A mark left in either file brings the game back at the next rebuild.
        ini = sys_dir / f"{system}_Favorites.ini"
        if ini.is_file() and _remove_line(ini, name, config.effective_atomic_tmp_dir, dry_run):
            change.unmarked.append(ini)
        if db is not None and game is not None and game.extra_attrs.get("favorite", "") == "1" \
                and _unmark_in_database(db.xml_path, name, config, dry_run):
            change.unmarked.append(db.xml_path)
    if wheel != WHEEL_OWN:
        entry = store.find(system, rom_name)
        while entry is not None:            # an older list can hold two spellings of it
            store.entries.remove(entry)
            store.marked_in.pop(_key(system, entry.rom_name), None)
            change.store_changed = True
            name = entry.rom_name
            entry = store.find(system, rom_name)
    change.rom_name = name

    if sys_dir is not None and wheel == WHEEL_FAVORITES:
        marks = _other_wheel_marks(sys_dir, system, db, game, name)
        listed = _find_favorites_txt(sys_dir)
        if listed is not None:
            try:
                text = _read_text_robust(listed)
            except OSError:
                text = ""
            if name.casefold() in {r.casefold() for r in _parse_favorites_txt(text)}:
                marks.insert(0, listed.name)
        if marks:
            change.notes.append(
                f"{system} still marks it as a favorite in {', '.join(marks)}, so the "
                "next 'fav rebuild' puts it back on the Favorites wheel. "
                "Use --wheel both to take it off its own wheel too."
            )
    if wheel == WHEEL_OWN and any(store.find(system, n) for n in (rom_name, name)):
        change.notes.append(
            "It is still on the Favorites wheel; --wheel both takes it off there too."
            + (" So does the next 'fav rebuild', unless it was the last favorite of its wheel."
               if store.marked_in.get(_key(system, name)) else "")
        )
    return change


def change_lines(change: FavoriteChange, *, removing: bool = False) -> list[tuple[str, str]]:
    """Report lines for a CLI: ``(kind, text)``, kind ``+``/``-`` (changed), ``=`` (nothing to do) or ``note``."""
    label = f"{change.system} :: {change.rom_name}"
    mark = "-" if removing else "+"
    lines: list[tuple[str, str]] = []
    if change.wheel != WHEEL_FAVORITES:
        if change.wheel_changed:
            lines.append((mark, f"{label}  ({change.system} wheel's favorites: {change.wheel_list})"))
        elif removing:
            if not change.unmarked:
                lines.append(("=", f"{label} isn't a favorite on the {change.system} wheel"))
        else:
            lines.append(("=", f"{label} is already a favorite on the {change.system} wheel"))
    lines.extend((mark, f"{label}  (its favorite mark in {path})") for path in change.unmarked)
    if change.wheel != WHEEL_OWN:
        if change.store_changed:
            lines.append((mark, f"{label}  (Favorites wheel; run 'fav rebuild --apply' to update it)"))
        elif removing:
            lines.append(("=", f"{label} isn't on the Favorites wheel"))
        else:
            lines.append(("=", f"{label} is already on the Favorites wheel"))
    if change.wheel == WHEEL_OWN and change.wheel_changed and not removing:
        lines.append(("note", "The Favorites wheel picks it up at its next 'fav rebuild', "
                              "as it does every wheel's own favorites."))
    lines.extend(("note", n) for n in change.notes)
    return lines


# ─── standalone CLI (python -m spindoctor.favorites …) ───────────────────────

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="spindoctor-fav",
        description="Manage cross-system HyperSpin favorites.",
    )
    # See spindoctor-recent's --version note: keeps every wheel-builder exe
    # independently version-checkable so the GUI can flag a stale copy.
    p.add_argument(
        "--version", action="version",
        version=f"%(prog)s ({__app_name__}) version {__version__}",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    p_add = sub.add_parser("add", help="Add a favorite")
    p_add.add_argument("system")
    p_add.add_argument("rom_name")
    p_add.add_argument("--wheel", choices=WHEEL_CHOICES, default=WHEEL_OWN,
                       help="own: the game's own wheel (default); favorites: "
                            "the Favorites wheel; both.")
    p_add.add_argument("--display-name", default=None)
    p_add.add_argument("--apply", action="store_true",
                       help="Save the favorite (default: dry-run preview).")

    p_rem = sub.add_parser("remove", help="Remove a favorite")
    p_rem.add_argument("system")
    p_rem.add_argument("rom_name")
    p_rem.add_argument("--wheel", choices=WHEEL_CHOICES, default=WHEEL_BOTH,
                       help="own: the game's own wheel; favorites: the "
                            "Favorites wheel; both (default).")
    p_rem.add_argument("--apply", action="store_true",
                       help="Remove the favorite (default: dry-run preview).")

    sub.add_parser("list", help="List current favorites")
    p_sync = sub.add_parser("sync", help="Add the favorites HyperSpin marks, and take off the ones it "
                                         "no longer marks")
    p_sync.add_argument("--verbose", action="store_true",
                        help="Print per-console scan detail.")
    p_sync.add_argument("--apply", action="store_true",
                        help="Save the favorites (default: dry-run preview).")

    p_reb = sub.add_parser("rebuild",
                           help="Regenerate the Favorites system + media + launchers")
    p_reb.add_argument("--media-mode",
                       choices=["link", "symlink", "copy", "auto", "none"],
                       default="auto")
    p_reb.add_argument("--apply", action="store_true",
                       help="Commit the rebuild (default: dry-run preview).")
    p_reb.add_argument("--verbose", action="store_true",
                       help="Print each media file copied/linked (src → dest).")

    p_clr = sub.add_parser(
        "clear",
        help="Empty the favorites store and remove the synthetic wheel from disk",
    )
    p_clr.add_argument(
        "--apply", action="store_true",
        help="Actually clear (default: dry-run preview).",
    )

    return p


def _stdout_sync_progress() -> tuple[Any, Any]:
    """Build ``(progress_cb, log_cb)`` that render the sync crawl on stdout.

    The progress callback overwrites a single counter line in place when
    stdout is a TTY (so the crawl doesn't flood the scrollback); when piped
    it stays silent and leaves the per-console detail (``log_cb``, verbose
    only) to carry the output.
    """
    is_tty = sys.stdout.isatty()
    state = {"width": 0}

    def progress_cb(index: int, total: int, system: str) -> None:
        if not is_tty:
            return
        msg = f"  scanning {system} ({index}/{total})…"
        pad = max(0, state["width"] - len(msg))
        state["width"] = len(msg)
        sys.stdout.write("\r" + msg + " " * pad)
        sys.stdout.flush()
        if index == total:
            sys.stdout.write("\r" + " " * (len(msg) + pad) + "\r")
            sys.stdout.flush()

    def log_cb(msg: str) -> None:
        if is_tty and state["width"]:
            sys.stdout.write("\r" + " " * state["width"] + "\r")
            state["width"] = 0
        print(msg)

    return progress_cb, log_cb


def _sync_and_print(
    args: argparse.Namespace, config: Config, store: FavoriteStore,
    src_cache: Optional[dict[str, Optional[HyperspinDatabase]]] = None,
) -> SyncResult:
    progress_cb, log_cb = _stdout_sync_progress()
    result = sync_native(store, config, progress_cb=progress_cb, log_cb=log_cb, src_cache=src_cache,
                         verbose=getattr(args, "verbose", False))
    saved: list[str] = []
    if args.apply:
        result, saved = save_synced(store, config, result)
    for w in result.warnings:
        print(f"WARNING: {w}", file=sys.stderr)
    for kind, text in sync_lines(result, applied=args.apply):
        print(f"  note: {text}" if kind == "note" else f"  {kind} {text}")
    for line in saved:
        print(f"  note: {line}")
    for note in result.notes:
        print(f"  note: {note}")
    return result


def main(argv: Optional[list[str]] = None) -> int:
    from ._compat import enable_windows_utf8_console
    enable_windows_utf8_console()
    args = _build_parser().parse_args(argv)
    config = load_config()
    try:
        return _run_command(args, config, load_store())
    except FavoritesUnreadableError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


def _run_command(args: argparse.Namespace, config: Config, store: FavoriteStore) -> int:
    _tmp_dir = config.effective_atomic_tmp_dir

    if args.cmd in ("add", "remove"):
        removing = args.cmd == "remove"
        if not args.apply:
            print("[DRY RUN] No favorites will be changed. Re-run with --apply to commit.")
        try:
            if removing:
                change = remove_favorite(store, config, args.system, args.rom_name,
                                         wheel=args.wheel, dry_run=not args.apply)
            else:
                change = add_favorite(store, config, args.system, args.rom_name,
                                      wheel=args.wheel, display_name=args.display_name,
                                      dry_run=not args.apply)
        except WheelFavoritesError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        if change.store_changed and args.apply:
            save_store(store, tmp_dir=_tmp_dir)
            # Drop mirrored media on removal so we don't leave orphans
            if removing and config.hyperspin_dir:
                target_names = _resolve_target_names(store.entries + [
                    FavoriteEntry(args.system, change.rom_name, change.rom_name, "")
                ])
                stale = target_names.get(f"{args.system}::{change.rom_name}")
                if stale:
                    remove_target(config.media_dir, store.target_system, stale)
        for kind, text in change_lines(change, removing=removing):
            print(f"  note: {text}" if kind == "note" else f"{kind} {text}")
        return 0

    if args.cmd == "list":
        if not store.entries:
            print("(no favorites)")
            return 0
        gone = gone_favorites(store.entries, config)
        for e in _sorted_entries(store.entries):
            print(f"  · {e.system} :: {e.rom_name}  [{e.display_name}]"
                  + ("  (off the wheel: its database no longer has the game)" if e in gone else ""))
        return 0

    if args.cmd == "sync":
        if not args.apply:
            print("[DRY RUN] No favorites will be saved. Re-run with --apply to commit.")
        result = _sync_and_print(args, config, store)
        print(f"{'Synced' if args.apply else 'Would sync'} {result.added} favorite(s) from per-system HyperSpin lists.")
        return 0

    if args.cmd == "rebuild":
        if not config.hyperspin_dir:
            print("ERROR: hyperspin_dir is not configured.", file=sys.stderr)
            return 1
        if not config.rocketlauncher_dir:
            print(
                "WARNING: rocketlauncher_dir is not configured — no system INI or "
                "PCLauncher INIs will be written.",
                file=sys.stderr,
            )
        elif not Path(config.rocketlauncher_dir).exists():
            print(
                f"WARNING: rocketlauncher_dir '{config.rocketlauncher_dir}' is "
                "configured but does not exist on disk — no system INI or "
                "PCLauncher INIs will be written.",
                file=sys.stderr,
            )
        if not args.apply:
            print("[DRY RUN] No files will be written. "
                  "Re-run with --apply to commit.")
        src_cache: dict[str, Optional[HyperspinDatabase]] = {}
        result = _sync_and_print(args, config, store, src_cache)
        if result.added:
            print(f"  {'synced' if args.apply else 'would sync'} {result.added} "
                  "favorite(s) from HyperSpin per-system lists.")
        elif not result.marked:
            print(
                "  sync: 0 found in HyperSpin per-system lists — add favorites "
                "with the F key in HyperSpin or use 'fav add'"
            )
        skip_media = args.media_mode == "none"
        mode = LinkMode.AUTO if skip_media else LinkMode(args.media_mode)
        summary = rebuild(store, config, media_mode=mode, skip_media=skip_media,
                          dry_run=not args.apply, src_cache=src_cache,
                          verbose=getattr(args, "verbose", False))
        for line in gone_lines(summary.gone, applied=args.apply):
            print(f"  note: {line}")
        print(f"Favorites system: {summary.target_system}")
        print(f"  entries:    {summary.entries}")
        print(f"  pruned:     {summary.pruned}")
        print(f"  db:         {summary.db_path}")
        print(f"  media:      linked={summary.media_linked} "
              f"copied={summary.media_copied} skipped={summary.media_skipped}")
        if summary.media_errors:
            print(f"  errors:     {len(summary.media_errors)}")
            for e in summary.media_errors[:5]:
                print(f"    - {e}", file=sys.stderr)
        print(f"  launchers:  {summary.inis_written}")
        if summary.system_ini_path:
            print(f"  system INI: {summary.system_ini_path}")
        else:
            print("  system INI: skipped (rocketlauncher_dir not set)")
        if args.apply:
            print_ledblinky_refresh(config, store.target_system)
        return 1 if summary.media_errors else 0

    if args.cmd == "clear":
        if not args.apply:
            print("[DRY RUN] No changes will be made. "
                  "Re-run with --apply to commit.")
        from .scrub import backed_up_before_clearing
        if not backed_up_before_clearing(config, store.target_system, apply=args.apply, favorites=True):
            return 1
        result = clear_favorites(store, config, dry_run=not args.apply)
        verb = "Would remove" if not args.apply else "Removed"
        target_system = store.target_system
        n = result.entries_cleared
        print(f"Clear favorites: {target_system}")
        if not args.apply:
            print(f"  {verb}: {n} entr{'y' if n == 1 else 'ies'} "
                  f"from {result.store_path}")
        else:
            print(f"  {verb}: {n} entr{'y' if n == 1 else 'ies'} from store "
                  f"({result.store_path})")
        w = result.wheel
        if w is not None:
            if w.db_removed:
                print(f"  {verb}: Databases/{target_system}/{target_system}.xml")
            else:
                print("  database: not found (nothing to remove)")
            print(f"  {verb}: {w.media_files_removed} media file(s) "
                  f"under Media/{target_system}/")
            print(f"  {verb}: {w.ini_files_removed} PCLauncher INI(s)")
            if w.errors:
                print(f"  {len(w.errors)} error(s):", file=sys.stderr)
                for e in w.errors[:5]:
                    print(f"    - {e}", file=sys.stderr)
        return 0 if not (result.wheel and result.wheel.errors) else 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
