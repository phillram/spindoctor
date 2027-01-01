"""Find media assets whose game no longer exists.

The audit command checks the *forward* direction: every game in the
database / ROM directory should have its media files present. This
module checks the *reverse* direction: every file under
``Media/<system>/...`` should correspond to a game that's still in the
database or ROM directory. Anything else is an orphan — a leftover
wheel, snap, video, or theme from a game that's been removed.

Deleting orphans can't be undone, so a file also counts as used when its game
is only hidden (its entry commented out), when it belongs to the parent of a
listed clone (HyperSpin can show the parent's video and theme), or when another
wheel plays its videos from this folder.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from .audit import RomPathIndex, find_system_roms, scan_roms
from .config import Config, get_system_overrides, get_systems
from .database import DatabaseParseError, find_database, load_database
from .mainmenu import MAIN_MENU_FOLDER
from .medialink import _read_hs_video_dir
from ._utils import win_safe_stem


# Media-directory layout under Media/<system>/. Mirrors check_media in audit.py
# and excludes "Themes" because those live as folders, not flat files.
_MEDIA_SUBDIRS = (
    ("Images/Wheel",       {".png", ".jpg", ".jpeg"}),
    ("Images/Backgrounds", {".png", ".jpg", ".jpeg"}),
    ("Images/Artwork1",    {".png", ".jpg", ".jpeg"}),
    ("Images/Artwork2",    {".png", ".jpg", ".jpeg"}),
    ("Images/Artwork3",    {".png", ".jpg", ".jpeg"}),
    ("Images/Artwork4",    {".png", ".jpg", ".jpeg"}),
    ("Video",              {".mp4", ".avi", ".flv", ".mkv"}),
    ("Video/Trailers",     {".mp4", ".avi", ".flv", ".mkv"}),
    ("Sound",              {".mp3", ".wav", ".ogg"}),
    ("Themes",             {".zip", ".swf"}),
)


@dataclass
class OrphanMedia:
    path: Path
    system: str
    media_type: str  # "Wheel" | "Backgrounds" | "Video" | ...

    @property
    def stem(self) -> str:
        return self.path.stem


@dataclass
class OrphanReport:
    system: str
    orphans: list[OrphanMedia] = field(default_factory=list)
    by_type: dict[str, int] = field(default_factory=dict)
    skipped: str = ""       # why nothing was looked for; "" when it was
    # Why the wheel's videos alone were left out; "" when they weren't.
    videos_skipped: str = ""


class MediaUse:
    """What several systems share: ROM folder listings, and which wheels play
    their videos from another wheel's folder. Build one per run."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.rom_index = RomPathIndex(config)
        self._video_users: Optional[dict[str, list[str]]] = None

    def video_users(self, folder: Path) -> list[str]:
        """The wheels whose HyperSpin settings name *folder* for their videos."""
        if self._video_users is None:
            self._video_users = {}
            settings = Path(self.config.hyperspin_dir) / "Settings"
            for system in get_systems(self.config):
                videos = _read_hs_video_dir(settings, system)
                if videos is not None:
                    self._video_users.setdefault(_folder_key(videos), []).append(system)
        return self._video_users.get(_folder_key(folder), [])


def _folder_key(folder: Path) -> str:
    return os.path.normcase(os.path.abspath(folder))


def _wheel_names(system_name: str, config: Config) -> set[str]:
    """The games of a wheel's list, the hidden ones and clones' parents included.
    Raises :class:`DatabaseParseError` when there is no list to read."""
    xml_path = find_database(system_name, config.databases_dir)
    if xml_path is None or not xml_path.is_file():
        # load_database takes a missing file for an empty list.
        raise DatabaseParseError(f"it has no database in {config.databases_dir / system_name}")
    try:
        db = load_database(system_name, config.databases_dir)
    except OSError as exc:
        raise DatabaseParseError(f"Can't read {xml_path}: {exc}") from exc
    games = db.games()
    parents = {(game.cloneof or "").strip() for game in games.values()}
    return {*games, *db.commented_out_names(), *(parents - {""})}


def _missing_rom_folder(system_name: str, config: Config, rom_index: RomPathIndex) -> str:
    """The wheel's first ROM folder that isn't there, or "".

    A game the list doesn't have is known by its ROM alone, so with the folder
    away (an unplugged drive) its media would look orphaned."""
    own = None
    if rom_index.look is not None and not get_system_overrides().get(system_name, {}).get("recursive_scan"):
        own = rom_index.look.source(system_name)
    if own is not None:
        for element, folder in own.folders:
            if folder is None or not folder.is_dir():
                return element
    if not config.roms_dir:
        return ""
    # RocketLauncher's settings name the folders, or none (a PC wheel); the
    # Main Menu's entries are wheels, which have no ROMs.
    folder = Path(config.roms_dir)
    if own is None and system_name.casefold() != MAIN_MENU_FOLDER.casefold():
        folder = folder / system_name
    return "" if folder.is_dir() else str(folder)


def find_orphan_media(system_name: str, config: Config, use: Optional[MediaUse] = None) -> OrphanReport:
    """Walk media folders and flag any file whose stem isn't a known game.

    Known games = the wheel's list (:func:`_wheel_names`) and its ROMs, in
    ``roms_dir`` or where RocketLauncher looks for them. Without the list or
    a ROM folder, nothing is flagged and :attr:`OrphanReport.skipped` says why.
    Multi-system callers pass one *use*.
    """
    report = OrphanReport(system=system_name)
    media_root = config.media_dir / system_name
    if not media_root.exists():
        return report

    use = use or MediaUse(config)
    try:
        known = _wheel_names(system_name, config)
    except DatabaseParseError as exc:
        report.skipped = str(exc)
        return report
    missing = _missing_rom_folder(system_name, config, use.rom_index)
    if missing:
        report.skipped = f"its ROM folder isn't there: {missing}"
        return report
    known.update(scan_roms(system_name, Path(config.roms_dir)))
    known.update(find_system_roms(system_name, config, known, use.rom_index).roms)
    known = {win_safe_stem(name).casefold() for name in known}

    for subdir, exts in _MEDIA_SUBDIRS:
        d = media_root / subdir
        if not d.exists() or not d.is_dir():
            continue
        borrowed: set[str] = set()
        for wheel in use.video_users(d) if subdir == "Video" else ():
            try:
                borrowed.update(win_safe_stem(name).casefold() for name in _wheel_names(wheel, config))
            except DatabaseParseError as exc:
                # Another wheel plays videos from here but its list can't be read:
                # its videos would look orphaned (and --apply deletes orphans).
                report.videos_skipped = f"{wheel} plays videos from here, and its games aren't known: {exc}"
                break
        if report.videos_skipped and subdir == "Video":
            continue
        for f in d.iterdir():
            if not f.is_file() or f.suffix.lower() not in exts:
                continue
            if (f.stem.casefold() in known or f.stem.casefold() in borrowed
                    or (subdir == "Themes" and f.stem.casefold() == "default")
                    or (subdir == "Sound" and f.stem.casefold() == "wheel click")):
                continue
            media_type = subdir.split("/")[-1]
            report.orphans.append(OrphanMedia(
                path=f, system=system_name, media_type=media_type,
            ))
            report.by_type[media_type] = report.by_type.get(media_type, 0) + 1

    # Theme folders: each game gets its own subfolder under Themes/<game>/
    theme_root = media_root / "Themes"
    if theme_root.exists():
        folders = {name.rstrip(".") for name in known}   # Windows drops a folder's last dot
        for entry in theme_root.iterdir():
            if (entry.is_dir() and entry.name.casefold() != "default"
                    and entry.name.casefold() not in folders):
                report.orphans.append(OrphanMedia(
                    path=entry, system=system_name, media_type="Themes",
                ))
                report.by_type["Themes"] = report.by_type.get("Themes", 0) + 1

    report.orphans.sort(key=lambda o: (o.media_type, o.path.name.lower()))
    return report


def delete_orphans(orphans: Iterable[OrphanMedia]) -> tuple[int, list[str]]:
    """Delete each orphan path. Returns (count_deleted, errors)."""
    import shutil
    deleted = 0
    errors: list[str] = []
    for o in orphans:
        try:
            if o.path.is_dir():
                shutil.rmtree(o.path)
            else:
                o.path.unlink()
            deleted += 1
        except OSError as e:
            errors.append(f"{o.path}: {e}")
    return deleted, errors
