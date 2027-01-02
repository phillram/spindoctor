"""Audit and scan logic for SpinDoctor."""
from __future__ import annotations

import os
import re
import warnings
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from ._utils import win_safe_stem, win_safe_folder
from .config import Config, MEDIA_TYPES, get_rom_extensions, get_system_overrides, get_systems, rom_extensions_of
from .database import GameEntry, load_database
from .media import MEDIA_DIR_MAP, MEDIA_SEARCH_EXTENSIONS
from .placeholders import PlaceholderIndex, is_list_name, read as read_placeholders
from .rl_rom_paths import _raw_game_names, _RomLookup
from .rocketlauncher import _EXE_EXCLUSION_PREFIXES, is_helper_program
from .romutils import clean_display_name, derive_pc_title, _find_best_normalized_match, normalize

# Stems that indicate an installer / helper, not the game itself: every prefix
# the PCLauncher INI writer leaves out (Inno Setup's ``unins000.exe``, Unity's
# ``UnityCrashHandler64.exe``, ...), plus a few more found in game folders.
# Those are only ranked lower, not kept from launching (rocketlauncher's
# NOT_GAME_PROGRAMS): a game's own program can start the same way ("Patch
# Quest"), and a game can be started through Uplay.
_JUNK_STEM_RE = re.compile(
    "^(" + "|".join(re.escape(p) for p in _EXE_EXCLUSION_PREFIXES + (
        "patch", "bugsplat", "easyanticheat", "uplay", "steam_api",
    )) + ")",
    re.IGNORECASE,
)

# Root-level .lnk / .url files whose stem starts with "Launch " are Windows
# per-game shortcuts created by some installers — they duplicate the real game
# entry that lives inside its own subfolder.
_LAUNCH_PREFIX_RE = re.compile(r'^launch[\s_]', re.IGNORECASE)


def _is_web_url(path: Path) -> bool:
    """Return True if *path* is a .url file whose URL= line is http(s)://."""
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.upper().startswith("URL="):
                return line[4:].strip().startswith(("http://", "https://"))
    except OSError:
        pass
    return False


# Extension preference order for picking one file from a game's subfolder.
_EXT_RANK = {".exe": 0, ".lnk": 1, ".bat": 2, ".url": 3}


def _pick_best_from_group(candidates: list[Path], folder: str = "") -> Optional[Path]:
    """Return the best game-launch file from a list in the same install folder.

    Prefers real .exe files over shortcuts, and deprioritizes known installer /
    helper names (setup, uninstall, config, redist, crash-reporter, etc.).  Then
    a program named like *folder*, the game's folder, comes first.  Skips .url
    files that point to a website.
    """
    folder_name = re.sub(r"[^a-z0-9]", "", folder.lower())
    valid = [p for p in candidates
             if not (p.suffix.lower() == ".url" and _is_web_url(p))]
    if not valid:
        return None

    def _score(p: Path) -> tuple:
        stem = p.stem.lower()
        ext_rank = _EXT_RANK.get(p.suffix.lower(), 99)
        is_junk = bool(_JUNK_STEM_RE.match(stem)) or is_helper_program(p.stem, folder)
        is_launcher = "launcher" in stem or "launch" in stem
        other_name = re.sub(r"[^a-z0-9]", "", stem) != folder_name
        depth = len(p.parts)
        return (is_junk, ext_rank, is_launcher, other_name, depth)

    return min(valid, key=_score)


@dataclass
class RomFileInfo:
    name: str
    path: Path
    extension: str


@dataclass
class MediaStatus:
    wheel: bool = False
    background: bool = False
    artwork: bool = False
    title: bool = False
    snap: bool = False
    fade: bool = False
    video: bool = False
    trailer: bool = False
    sound: bool = False
    theme: bool = False

    def missing(self) -> list[str]:
        return [t for t in MEDIA_TYPES if not getattr(self, t, False)]

    def has_all(self) -> bool:
        return all(getattr(self, t, False) for t in MEDIA_TYPES)

    def present(self) -> list[str]:
        return [t for t in MEDIA_TYPES if getattr(self, t, False)]


@dataclass
class FuzzyMatchEntry:
    """A ROM that has no exact DB entry but closely resembles one."""
    rom_name: str
    db_name: str
    score: float
    db_entry: Optional[GameEntry]


@dataclass
class GameAuditEntry:
    rom_name: str
    in_database: bool
    rom_exists: bool
    db_entry: Optional[GameEntry]
    media: MediaStatus = field(default_factory=MediaStatus)
    missing_metadata: list[str] = field(default_factory=list)
    ignored: bool = False
    # Optional MAME -listxml enrichment.  None means "not checked"; True/False
    # are populated only when config.mame_executable is set and the system
    # routes through MAME.
    has_mame_input: Optional[bool] = None
    # The ROM file the audit found (None when rom_exists is False).
    rom_path: Optional[Path] = None
    # A ROM file whose <game> entry is commented out (<!-- -->) in the
    # database: hidden on purpose, so neither listed nor missing.
    commented_out: bool = False
    # False when the media weren't looked at (--no-media): *media* is then
    # empty, which doesn't mean the files are missing.
    media_checked: bool = True

    @property
    def needs_attention(self) -> bool:
        return (
            not self.ignored
            and not self.commented_out
            and (
                not self.in_database
                or not self.rom_exists
                or bool(self.missing_metadata)
                or (self.media_checked and not self.media.has_all())
            )
        )


@dataclass
class SystemAuditResult:
    system_name: str
    total_roms: int = 0
    total_db_entries: int = 0
    roms_in_db: int = 0
    roms_not_in_db: int = 0
    db_entries_no_rom: int = 0
    ignored_count: int = 0
    entries: list[GameAuditEntry] = field(default_factory=list)
    fuzzy_matches: list[FuzzyMatchEntry] = field(default_factory=list)
    # Populated when MAME -listxml enrichment was requested but failed
    # (mame_executable misconfigured, MAME crashed, system not recognized
    # by the installed MAME, etc.). Without surfacing this, every ROM
    # silently reports "no control data" — indistinguishable from a real
    # MAME entry that genuinely lacks input mappings.
    listxml_error: Optional[str] = None
    # RocketLauncher Rom_Path folders this wheel shares with other systems
    # (several MAME-based wheels pointing at one MAME folder) → those systems.
    # Their other ROMs aren't this wheel's, so they're left out of entries,
    # total_roms and "ROMs not in DB".  See find_system_roms().
    shared_rom_folders: dict[str, list[str]] = field(default_factory=dict)
    media_checked: bool = True   # as in GameAuditEntry, for the whole system

    @property
    def roms_only(self) -> list[GameAuditEntry]:
        return [e for e in self.entries
                if e.rom_exists and not e.in_database and not e.ignored and not e.commented_out]

    @property
    def commented_out_roms(self) -> list[GameAuditEntry]:
        """ROM files whose ``<game>`` entry is commented out: hidden on purpose."""
        return [e for e in self.entries if e.commented_out and not e.ignored]

    @property
    def db_only(self) -> list[GameAuditEntry]:
        return [e for e in self.entries if e.in_database and not e.rom_exists and not e.ignored]

    @property
    def missing_metadata_entries(self) -> list[GameAuditEntry]:
        return [e for e in self.entries if e.missing_metadata and not e.ignored]

    @property
    def missing_media_entries(self) -> list[GameAuditEntry]:
        if not self.media_checked:
            return []
        return [e for e in self.entries if e.in_database and e.media.missing() and not e.ignored]

    @property
    def matched(self) -> list[GameAuditEntry]:
        return [e for e in self.entries if e.rom_exists and e.in_database]


def _disc_part_names(folder: Path, names: Iterable[str], suffixes: Iterable[str]) -> set[str]:
    """Lower-cased names among *names* (files in *folder*) that a launchable disc
    sheet or playlist there is made of: tracks of a ``.cue``, discs of an
    ``.m3u``. They belong to that game and are never games of their own, so a
    ``.bin`` track isn't listed, curated or reported as a duplicate by itself.
    Only sheets with an extension in *suffixes* (what can be launched) count."""
    from .discs import SHEET_EXTENSIONS, sheet_parts

    launchable = {x.lower() for x in suffixes}
    parts: set[str] = set()
    for name in names:
        ext = os.path.splitext(name)[1].lower()
        if ext in SHEET_EXTENSIONS and ext in launchable:
            parts.update(p.name.lower() for p in sheet_parts(folder / name))
    return parts


def disc_parts_among(paths: Iterable[Path]) -> set[Path]:
    """Of *paths*, the ones a sheet or playlist among them is made of (tracks of
    a ``.cue``, discs of an ``.m3u``): parts of that game, not games."""
    from .discs import SHEET_EXTENSIONS, sheet_parts

    paths = list(paths)
    wanted = {os.path.normcase(str(p)): p for p in paths}
    parts: set[Path] = set()
    for p in paths:
        if p.suffix.lower() in SHEET_EXTENSIONS:
            for part in sheet_parts(p):
                hit = wanted.get(os.path.normcase(str(part)))
                if hit is not None:
                    parts.add(hit)
    return parts


def scan_roms(system_name: str, roms_dir: Path, overrides: Optional[dict] = None) -> dict[str, RomFileInfo]:
    """ROM files in ``<roms_dir>/<system_name>``, by SpinDoctor's extension map.

    *overrides* stand in for the system's saved settings, file types included.

    ``audit`` goes through :func:`find_system_roms`, which looks where
    RocketLauncher looks and falls back to this.
    """
    system_rom_dir = roms_dir / system_name
    if not system_rom_dir.exists():
        return {}
    if overrides is None:
        extensions = get_rom_extensions(system_name)
        ovr = get_system_overrides().get(system_name, {})
    else:
        extensions, ovr = rom_extensions_of(",".join(map(str, overrides["rom_extensions"]))), overrides
    if ovr.get("recursive_scan"):
        return _scan_recursive(
            system_rom_dir,
            extensions,
            ovr.get("title_strategy", "smart"),
        )
    roms: dict[str, RomFileInfo] = {}
    for rom_path in system_rom_dir.iterdir():
        if rom_path.is_file() and rom_path.suffix.lower() in extensions:
            roms[rom_path.stem] = RomFileInfo(
                name=rom_path.stem,
                path=rom_path,
                extension=rom_path.suffix.lower(),
            )
    return roms


def _scan_recursive(
    system_rom_dir: Path,
    extensions: list[str],
    title_strategy: str,
) -> dict[str, RomFileInfo]:
    """Walk *system_rom_dir* recursively, returning ONE entry per game slot.

    A "slot" is the immediate child of *system_rom_dir* — either a per-game
    subfolder (the common case) or a root-level file.  Grouping by slot and
    picking the best candidate per slot enforces the "one game per folder"
    rule: a folder that contains both ``Peglin.exe`` and ``PeglinLauncher.exe``
    produces a single "Peglin" entry, not two.

    Additional filters applied to root-level files:
    - ``.url`` files whose ``URL=`` line is an http(s):// address are skipped
      (website shortcuts left behind by pirated-game packages).
    - ``.lnk`` / ``.url`` files whose stem starts with "Launch " are skipped
      (Windows per-game launch shortcuts that duplicate the game's own folder).
    """
    ext_set = {e.lower() for e in extensions}

    # ── Collect all matching files grouped by their top-level slot ────────────
    by_slot: dict[Path, list[Path]] = defaultdict(list)
    for rom_path in system_rom_dir.rglob("*"):
        if not rom_path.is_file() or rom_path.suffix.lower() not in ext_set:
            continue
        try:
            rel = rom_path.relative_to(system_rom_dir)
            slot = system_rom_dir / rel.parts[0]
        except (ValueError, IndexError):
            slot = rom_path
        by_slot[slot].append(rom_path)

    # ── Pick one representative per slot and derive its title ─────────────────
    roms: dict[str, RomFileInfo] = {}
    for slot in sorted(by_slot):
        candidates = by_slot[slot]

        if slot.is_file():
            # Root-level file: apply extra junk filters before accepting.
            if slot.suffix.lower() == ".url" and _is_web_url(slot):
                continue
            if (slot.suffix.lower() in {".lnk", ".url"}
                    and _LAUNCH_PREFIX_RE.match(slot.stem)):
                continue
            best = slot
        else:
            best = _pick_best_from_group(candidates, slot.name)
            if best is None:
                continue

        title = derive_pc_title(best, system_rom_dir, title_strategy)
        if title in roms:
            # First slot wins (deduplication is intended: in "smart" mode a
            # launcher.exe and its desktop shortcut both resolve to the game's
            # name).  But under title_strategy="stem" a collision usually means
            # two DIFFERENT games happen to share a launcher filename (e.g. both
            # ship "Launcher.exe") — silently dropping the second made a whole
            # game vanish from the audit with no trace, so surface that case.
            if title_strategy == "stem":
                warnings.warn(
                    f"Duplicate title {title!r} in {system_rom_dir.name}: keeping "
                    f"{roms[title].path}, skipping {best}. Rename a folder or use a "
                    f"different title_strategy so both games get a distinct name.",
                    RuntimeWarning,
                    stacklevel=2,
                )
            continue
        roms[title] = RomFileInfo(
            name=title,
            path=best,
            extension=best.suffix.lower(),
        )
    return roms


# ─── ROMs where RocketLauncher looks for them ────────────────────────────────


@dataclass
class SystemRoms:
    """What :func:`find_system_roms` found for one system."""
    roms: dict[str, RomFileInfo]
    # Rom_Path folders shared with other systems → those systems.  Only this
    # system's own games are taken from them.
    shared_folders: dict[str, list[str]] = field(default_factory=dict)


class RomPathIndex:
    """RocketLauncher ROM settings and folder listings for one run.

    Several wheels point at the same 36,000-file MAME folder, so build one
    index per command and pass it to every :func:`audit_system` call: each
    settings file is then read once and each folder listed once, however
    many wheels use it.  Does nothing when ``rocketlauncher_dir`` is unset.
    """

    def __init__(self, config: Config):
        self.config = config
        self.look: Optional[_RomLookup] = (
            _RomLookup(Path(config.rocketlauncher_dir)) if config.rocketlauncher_dir else None
        )
        self._users: Optional[dict[str, list[str]]] = None

    def users(self, folder: Path) -> list[str]:
        """Every known system (``spindoctor systems``) whose ``Rom_Path`` includes *folder*."""
        if self._users is None:
            self._users = {}
            if self.look is not None:
                for system in get_systems(self.config):
                    src = self.look.source(system)
                    if src is None:
                        continue
                    for _el, f in src.folders:
                        if f is not None:
                            names = self._users.setdefault(os.path.normcase(str(f)), [])
                            if system not in names:
                                names.append(system)
        return self._users.get(os.path.normcase(str(folder)), [])


def find_system_roms(
    system_name: str,
    config: Config,
    game_names: Iterable[str] = (),
    rom_index: Optional[RomPathIndex] = None,
) -> SystemRoms:
    """Find *system_name*'s ROM files where RocketLauncher looks for them.

    With ``rocketlauncher_dir`` configured and a ``Rom_Path`` in the system's
    RocketLauncher settings, every ``Rom_Path`` folder is listed for
    ``<folder>\\<name>.<ext>`` and ``<folder>\\<name>\\<name>.<ext>`` with the
    system's ``Rom_Extension`` list (see :mod:`spindoctor.rl_rom_paths`).
    *game_names* (the database's games) are then individually looked up
    exactly as RocketLauncher looks for them: under the name as the XML
    writes it (trailing spaces included), with ``Games.ini`` ``Emulator=``
    overrides, ``System=`` overrides (that system's ``Rom_Path`` and
    ``Rom_Match_Extension``) and ``Rom_Match_Extension``.

    A ``Rom_Path`` folder that other systems use too (several MAME-based
    wheels sharing the MAME folder) only supplies this system's own games:
    the rest of its files belong to those wheels, and listing them as "ROMs
    not in DB" would bury the real findings.  The system named like the
    folder (``MAME`` for ``...\\MAME``) still gets the full listing.

    Otherwise (no RocketLauncher, no settings or ``Rom_Path`` for the system,
    no extension RocketLauncher would try, or a ``recursive_scan`` PC
    library) this is :func:`scan_roms` on ``<roms_dir>/<system>``.  Except for
    recursive libraries, usable per-game overrides are still looked up.
    """
    index = rom_index if rom_index is not None else RomPathIndex(config)
    if index.look is not None and not get_system_overrides().get(system_name, {}).get("recursive_scan"):
        found = _scan_rom_paths(system_name, index, game_names)
        if found is not None:
            return found
    return SystemRoms(roms=scan_roms(system_name, Path(config.roms_dir)))


def system_rom_folders(system_name: str, config: Config) -> list[Path]:
    """The folders *system_name*'s games are in: its ``Rom_Path`` ones in
    RocketLauncher, else ``<roms_dir>/<system>``."""
    look = RomPathIndex(config).look
    source = None
    if look is not None and not get_system_overrides().get(system_name, {}).get("recursive_scan"):
        source = look.source(system_name)
    folders = [folder for _element, folder in source.folders if folder is not None] if source is not None else []
    return folders or ([Path(config.roms_dir) / system_name] if config.roms_dir else [])


def missing_rom_folders(system_name: str, config: Config, game_names: Iterable[str] = (),
                        rom_index: Optional[RomPathIndex] = None) -> list[str]:
    """Folders :func:`find_system_roms` looks in that can't be listed now.

    With one of them on a drive that isn't connected, every game kept there
    looks deleted, so nothing may be removed for having no ROM.  *game_names*
    adds the folders of the systems their ``Games.ini`` ``System=`` names.
    """
    look = (rom_index if rom_index is not None else RomPathIndex(config)).look
    roms = Path(config.roms_dir) / system_name
    folders: list[tuple[str, Optional[Path]]] = [(str(roms), roms)]
    if look is not None and not get_system_overrides().get(system_name, {}).get("recursive_scan"):
        if not look.rl_dir.is_dir():  # its settings say where the games are
            return [str(look.rl_dir)]
        own = look.source(system_name)
        if own is not None and own.exts and any(folder is not None for _el, folder in own.folders):
            folders = list(own.folders)
        overrides = look.game_overrides(system_name)
        for name in game_names:
            emulator, other = overrides.get(name.lower(), ("", ""))
            borrowed = look.source(other, emulator) if other else None
            folders += borrowed.folders if borrowed is not None else []
    out: list[str] = []
    for element, folder in folders:
        if folder is not None and (look.listing(folder) is not None if look is not None else folder.is_dir()):
            continue
        shown = element if folder is None or element == str(folder) else f"{element} ({folder})"
        if shown not in out:
            out.append(shown)
    return out


def system_rom_files(system_name: str, config: Config,
                     rom_index: Optional[RomPathIndex] = None) -> list[Path]:
    """Every file of *system_name* that RocketLauncher could launch, every format
    of a game included (``Game.zip`` and ``Game.7z`` both), for ``find-dupes``.

    Looks where :func:`find_system_roms` looks: the system's own ``Rom_Path``
    folders with its ``Rom_Extension`` list (folders shared with other wheels
    are left to the wheel named like them), else ``<roms_dir>/<system>`` with
    SpinDoctor's extension list. Never listed as games of their own: tracks
    and discs a launchable sheet or playlist names, the data beside a
    ``.ccd`` / ``.mds``, and a ``.txt`` beside a same-named game file (a
    readme or an OpenBOR note, where the ``.txt`` isn't what launches).
    """
    if get_system_overrides().get(system_name, {}).get("recursive_scan"):
        return [info.path for info in scan_roms(system_name, Path(config.roms_dir)).values()]
    index = rom_index if rom_index is not None else RomPathIndex(config)
    look = index.look
    own = look.source(system_name) if look is not None else None
    folders: list[Path] = []
    for _el, folder in own.folders if own is not None else ():
        if folder is not None and folder not in folders:
            folders.append(folder)
    out: list[Path] = []
    if look is not None and own is not None and own.exts and folders:
        suffixes = [f".{ext}".lower() for ext in own.exts]
        for folder in folders:
            others = [s for s in index.users(folder) if s.lower() != system_name.lower()]
            if others and folder.name.lower() != system_name.lower():
                continue
            listed = look.listing(folder)
            if listed is not None:
                out += _launchable(folder, list(listed[0].values()), suffixes)
        return out
    folder = Path(config.roms_dir) / system_name
    try:
        names = [e.name for e in os.scandir(folder) if e.is_file()]
    except OSError:
        return []
    return _launchable(folder, names, [x.lower() for x in get_rom_extensions(system_name)])


def _launchable(folder: Path, names: list[str], suffixes: list[str]) -> list[Path]:
    """*names* in *folder* that are games: see :func:`system_rom_files`."""
    from .discs import SHEET_EXTENSIONS

    parts = _disc_part_names(folder, names, suffixes)
    by_stem: dict[str, list[str]] = defaultdict(list)
    for name in names:
        low = name.lower()
        if low in parts:
            continue
        ext = next((x for x in suffixes if low.endswith(x) and len(low) > len(x)), None)
        if ext is not None:
            by_stem[low[:-len(ext)]].append(name)
    out: list[Path] = []
    for group in by_stem.values():
        exts = {os.path.splitext(n)[1].lower() for n in group}
        if exts & set(SHEET_EXTENSIONS):  # Game.cue beside Game.bin: the sheet is the game
            group = [n for n in group if os.path.splitext(n)[1].lower() in SHEET_EXTENSIONS]
        elif ".txt" in exts and len(exts) > 1:
            group = [n for n in group if not n.lower().endswith(".txt")]
        out += [folder / n for n in group]
    return out


def _scan_rom_paths(
    system_name: str, index: RomPathIndex, game_names: Iterable[str],
) -> Optional[SystemRoms]:
    """List the default source (or legacy folder), then resolve database games
    through their effective RocketLauncher settings."""
    look = index.look
    if look is None:
        return None
    own = look.source(system_name)
    folders: list[Path] = []
    for _el, folder in own.folders if own is not None else ():
        if folder is not None and folder not in folders:
            folders.append(folder)

    found: dict[str, RomFileInfo] = {}  # lower-cased name → ROM
    shared: dict[str, list[str]] = {}
    use_rl = own is not None and bool(own.exts) and bool(folders)
    if use_rl:
        for folder in folders:
            others = [s for s in index.users(folder) if s.lower() != system_name.lower()]
            if others and folder.name.lower() != system_name.lower():
                shared[str(folder)] = others
                continue
            for low, rom in _list_rom_folder(look, folder, own.exts).items():
                found.setdefault(low, rom)
    else:
        found = {
            name.lower(): rom for name, rom in
            scan_roms(system_name, Path(index.config.roms_dir)).items()
        }

    # Bulk listings describe the default emulator, not necessarily the game.
    # Resolve every database game through its effective source, even when a
    # same-named default ROM exists.  With legacy scanning, only explicit
    # overrides replace the fallback result.
    names = list(game_names)
    raw = _raw_game_names(system_name, index.config.databases_dir) if names else {}
    overrides = look.game_overrides(system_name)
    for name in names:
        low = name.lower()
        emu, other = overrides.get(low, ("", ""))
        if not use_rl and not (emu or other):
            continue
        found.pop(low, None)
        as_written = raw.get(name)
        if as_written:
            found.pop(as_written.lower(), None)
        src = look.source(other or system_name, emu)
        if src is None:
            continue  # System= names a system with no settings
        hit = look.find(src, [as_written or name])
        if hit is not None:
            found[low] = RomFileInfo(name=name, path=hit, extension=hit.suffix.lower())
    return SystemRoms(roms={r.name: r for r in found.values()}, shared_folders=shared)


def _list_rom_folder(look: _RomLookup, folder: Path, exts: list[str]) -> dict[str, RomFileInfo]:
    """Every game RL could launch from *folder* with *exts*, keyed by
    lower-cased name: ``<folder>\\<name>.<ext>`` and
    ``<folder>\\<name>\\<name>.<ext>``.  A game with several matching files
    gets the one whose extension comes first in ``Rom_Extension``, as in RL."""
    listed = look.listing(folder)
    if listed is None:
        return {}
    files, subdirs = listed
    suffixes = [f".{ext}" for ext in exts]
    best: dict[str, tuple[int, RomFileInfo]] = {}
    for low, real in files.items():
        for rank, suffix in enumerate(suffixes):
            if low.endswith(suffix) and len(low) > len(suffix):
                key = low[:-len(suffix)]
                if key not in best or rank < best[key][0]:
                    best[key] = (rank, RomFileInfo(
                        name=real[:-len(suffix)], path=folder / real, extension=suffix,
                    ))
                break
    for low, real in subdirs.items():
        if low in best:
            continue  # already found as <name>.<ext>
        inner = look.listing(folder / real)
        if inner is None:
            continue
        for rank, suffix in enumerate(suffixes):
            if low + suffix in inner[0]:
                best[low] = (rank, RomFileInfo(
                    name=real, path=folder / real / inner[0][low + suffix], extension=suffix,
                ))
                break
    return {key: rom for key, (_rank, rom) in best.items()}


_MEDIA_SLOTS = {
    kind: ("/".join(parts), MEDIA_SEARCH_EXTENSIONS[kind])
    for kind, parts in MEDIA_DIR_MAP.items()
}


class MediaIndex:
    """One read-only media snapshot per system, never cached between operations.

    Files that only stand in for missing media (:mod:`spindoctor.placeholders`)
    don't count: their game is still missing them."""

    def __init__(self, system_name: str, media_base: Path) -> None:
        self._stems: dict[str, set[str]] = {}
        self._theme_names: set[str] = set()
        for kind, (subdir, extensions) in _MEDIA_SLOTS.items():
            folder = media_base / system_name / subdir
            found: dict[str, int] = {}
            listed = False
            self._stems[kind] = set()
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        try:
                            if kind == "theme" and (entry.is_file() or entry.is_dir()):
                                self._theme_names.add(entry.name.casefold())
                            ext = os.path.splitext(entry.name)[1]
                            if ext.lower() not in extensions:
                                listed = listed or is_list_name(entry.name)
                                continue
                            size = entry.stat().st_size if entry.is_file() else 0
                            if size > 0:
                                found[entry.name.casefold()] = size
                        except OSError:
                            continue
            except OSError:
                continue
            standins = read_placeholders(folder) if listed else {}
            self._stems[kind] = {
                os.path.splitext(name)[0] for name, size in found.items()
                if name not in standins or standins[name].size != size
            }

    def check(self, game_name: str) -> MediaStatus:
        stem = win_safe_stem(game_name).casefold()
        status = MediaStatus(**{kind: stem in names for kind, names in self._stems.items()})
        status.theme = status.theme or win_safe_folder(game_name).casefold() in self._theme_names
        return status


def check_media(game_name: str, system_name: str, media_base: Path) -> MediaStatus:
    """Check a single game without listing entire media folders."""
    folder_name, game_name = win_safe_folder(game_name), win_safe_stem(game_name)
    sys_dir = media_base / system_name
    status = MediaStatus()

    for kind, (subdir, extensions) in _MEDIA_SLOTS.items():
        setattr(status, kind, _exists(sys_dir / subdir, game_name, extensions))
    status.theme = status.theme or (sys_dir / "Themes" / folder_name).exists()
    return status


def _exists(directory: Path, stem: str, extensions: Iterable[str]) -> bool:
    if not directory.exists():
        return False
    standins = PlaceholderIndex()
    for ext in extensions:
        try:
            path = directory / f"{stem}{ext}"
            if path.is_file() and path.stat().st_size > 0 and not standins.is_placeholder(path):
                return True
        except OSError:
            pass
    return False


def audit_system(
    system_name: str,
    config: Config,
    check_media_flag: bool = True,
    fuzzy: bool = True,
    check_mame_controls: bool = True,
    rom_index: Optional[RomPathIndex] = None,
) -> SystemAuditResult:
    """Full audit of one system: ROMs vs database vs media, with fuzzy matching.

    ROMs are found where RocketLauncher looks for them when it's configured
    (:func:`find_system_roms`).  Multi-system callers pass one shared
    *rom_index* so each ROM folder is listed once per run.
    """
    result = SystemAuditResult(system_name=system_name, media_checked=check_media_flag)

    db = load_database(system_name, config.databases_dir)
    db_games = db.games()
    found = find_system_roms(system_name, config, db_games, rom_index)
    roms = found.roms
    result.shared_rom_folders = found.shared_folders

    # Optional: load MAME -listxml input data when configured + system is arcade-ish.
    listxml_lookup: dict[str, bool] = {}
    program = ""
    if check_mame_controls:
        from .ledblinky import mame_program_for
        program = mame_program_for(config, system_name)
    # MAME-named wheels, and wheels RocketLauncher runs on another MAME build
    # (HBMAME, MAME 0.237 for handhelds): each checked against its own build.
    if program and (_is_mame_system(system_name) or program != config.mame_executable):
        try:
            from .ledblinky import load_listxml_for_system
            # The wheel's build, and each game Games.ini runs on another one.
            info_map = load_listxml_for_system(config, system_name)
            listxml_lookup = {
                name: info.has_input for name, info in info_map.items()
            }
            # A game the MAME module starts under another name (MameRomName:
            # the 4-player ...xbox hacks) has that ROM's controls.
            from .ledblinky_library import mame_rom_names
            for alias, real in mame_rom_names(config).items():
                if alias not in listxml_lookup and real in listxml_lookup:
                    listxml_lookup[alias] = listxml_lookup[real]
        except Exception as exc:  # noqa: BLE001 — surface via result
            # Capture the failure so callers can report it; without
            # this, every ROM gets a misleading "no control data" tag.
            listxml_lookup = {}
            result.listxml_error = f"{type(exc).__name__}: {exc}"

    result.total_roms = len(roms)
    result.total_db_entries = len(db_games)

    # Build a CASE-INSENSITIVE union of ROM stems and DB entry names.  The
    # cabinet's NTFS filesystem and HyperSpin both treat name case as
    # insignificant, so a ROM "Pac-Man" and a DB entry "pac-man" are the SAME
    # game — matching them case-sensitively reported one working game as two
    # separate problems (both "ROM not in DB" and "DB entry has no ROM").
    # Fold on lower-case; keep the first-seen original name for display, with
    # the DB name preferred as HyperSpin's canonical spelling.
    roms_by_lower: dict[str, str] = {}
    for k in roms:
        roms_by_lower.setdefault(k.lower(), k)
    db_by_lower: dict[str, str] = {}
    for k in db_games:
        db_by_lower.setdefault(k.lower(), k)
    # Games hidden by commenting out their <game> entry (older builds,
    # HyperList, hand edits): their files stay, but they're off the wheel on
    # purpose, so they aren't "not in DB" and update-db doesn't bring them back.
    commented_out = {name.lower() for name in db.commented_out_names()}

    db_name_list = list(db_games.keys())
    media_index = MediaIndex(system_name, config.media_dir) if check_media_flag and config.hyperspin_dir else None

    # Track which DB entries have been claimed by a ROM (exact or fuzzy)
    claimed_db_names: set[str] = set()

    # Iterate in sorted order so entry order — and therefore the fuzzy-match
    # pass below — is deterministic (set iteration order is randomized per
    # process, which made ambiguous fuzzy matches non-reproducible).
    ignored = config.ignored_names(system_name)
    for low in sorted(set(roms_by_lower) | set(db_by_lower)):
        rom_key = roms_by_lower.get(low)
        db_key = db_by_lower.get(low)
        rom_exists = rom_key is not None
        in_database = db_key is not None
        db_entry = db_games.get(db_key) if db_key is not None else None
        name = db_key or rom_key  # canonical display name
        is_ignored = name.casefold() in ignored

        if in_database and rom_exists:
            claimed_db_names.add(db_key)

        media = (
            media_index.check(name)
            if media_index is not None
            else MediaStatus()
        )
        missing_meta = db_entry.missing_fields() if db_entry else []

        controls_state: Optional[bool] = None
        if listxml_lookup:
            controls_state = listxml_lookup.get(name, listxml_lookup.get(low))

        entry = GameAuditEntry(
            rom_name=name,
            in_database=in_database,
            rom_exists=rom_exists,
            db_entry=db_entry,
            media=media,
            missing_metadata=missing_meta,
            ignored=is_ignored,
            has_mame_input=controls_state,
            rom_path=roms[rom_key].path if rom_key is not None else None,
            commented_out=rom_exists and not in_database and low in commented_out,
            media_checked=check_media_flag,
        )
        result.entries.append(entry)

        if is_ignored:
            result.ignored_count += 1

    # Fuzzy pass: for ROMs with no exact DB match, find near-matches
    if fuzzy and db_name_list:
        candidates = [(name, normalize(name)) for name in db_name_list if name not in claimed_db_names]
        for entry in result.entries:
            if (entry.rom_exists and not entry.in_database and not entry.ignored
                    and not entry.commented_out):
                match = _find_best_normalized_match(
                    normalize(entry.rom_name),
                    (pair for pair in candidates if pair[0] not in claimed_db_names),
                    threshold=config.match_threshold,
                )
                if match:
                    db_name, score = match
                    result.fuzzy_matches.append(
                        FuzzyMatchEntry(
                            rom_name=entry.rom_name,
                            db_name=db_name,
                            score=score,
                            db_entry=db_games.get(db_name),
                        )
                    )
                    claimed_db_names.add(db_name)

    result.roms_in_db = sum(1 for e in result.entries if e.rom_exists and e.in_database)
    result.roms_not_in_db = len(result.roms_only)
    result.db_entries_no_rom = sum(
        1 for e in result.entries if e.in_database and not e.rom_exists and not e.ignored
    )
    result.entries.sort(key=lambda e: e.rom_name.lower())
    result.fuzzy_matches.sort(key=lambda f: f.score, reverse=True)
    return result


def keeps_title_case(system_name: str) -> bool:
    """True when *system_name* is set up as a PC library (``add-pc-system``'s
    ``title_strategy`` / ``recursive_scan``, or PCLauncher as its emulator in
    ``system_overrides``): its game names come from install folders and
    shortcuts, written as titles already, so new descriptions keep their case.
    """
    ovr = get_system_overrides().get(system_name)
    if not isinstance(ovr, dict):
        return False
    return bool(ovr.get("title_strategy") or ovr.get("recursive_scan")
                or str(ovr.get("emulator") or "").strip().lower() == "pclauncher")


def build_stub_entry(rom_name: str, strip_variants: bool = False, *,
                     system_name: str = "", keep_case: Optional[bool] = None) -> GameEntry:
    """Create a minimal stub GameEntry from a ROM filename stem.

    The description keeps the name's own case when *keep_case* is True, or,
    when it isn't given, when *system_name* is a PC library
    (:func:`keeps_title_case`); otherwise each word's first letter is raised.
    """
    if keep_case is None:
        keep_case = bool(system_name) and keeps_title_case(system_name)
    description = clean_display_name(rom_name, strip_variants=strip_variants,
                                     keep_case=keep_case)
    return GameEntry(name=rom_name, description=description)


_MAME_SYSTEM_HINTS = ("mame", "arcade", "neogeo", "neo geo", "cps1", "cps2", "cps3")


def _is_mame_system(system_name: str) -> bool:
    s = system_name.lower()
    return any(h in s for h in _MAME_SYSTEM_HINTS)
