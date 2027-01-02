"""Multi-disc validation for PS1/PS2/Saturn/Dreamcast layouts.

Four checks, run per wheel by ``check-discs``:

1. **Disc completeness** — when the wheel has ``Game (Disc 2).cue``, we
   expect ``Disc 1`` (and any disc numbered between) to be present, in the
   same folder or another one. A missing intermediate disc is reported.

2. **m3u integrity** — when an ``.m3u`` playlist is present, every line
   inside must resolve to a file relative to the playlist. Stale lines or
   missing referenced files are reported.

3. **Disc sheets** — every ``FILE`` line of a ``.cue`` and every track line
   of a ``.gdi`` must name a file beside the sheet, a ``.gdi`` must list as
   many tracks as its first line says, and a ``.cue`` track must not start
   past the end of its ``BINARY`` file (a cut-short dump).

4. **One entry per disc** — wheel entries whose names differ only by a
   disc, disk or side ("Game (Disc 1)", "Game (Disc 2)") show one game
   several times. Reported for information, with how to make one entry.

:func:`split_playlist_discs` lets ``update-db`` leave out disc files an
``.m3u`` already plays as part of another game.
"""
from __future__ import annotations

import os
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Callable, Iterable, Optional

from ._text import read_windows_text
from .config import Config
from .database import find_database, load_database


_DISC_RE = re.compile(
    r"^(?P<base>.+?)\s*\(\s*Disc\s*(?P<n>\d+)[^)]*\)\s*$",
    re.IGNORECASE,
)
_RETIRED_FOLDER = "_retired"  # curate.RETIRED_SUBFOLDER; curate imports this module
DISC_EXTENSIONS = {".bin", ".cue", ".chd", ".iso", ".img", ".gdi", ".cdi"}
_DISC_EXTS = DISC_EXTENSIONS


def disc_identity(stem: str) -> Optional[tuple[str, int]]:
    """Return (base title, disc number), or None for an unnumbered stem."""
    match = _DISC_RE.match(stem)
    if match is None:
        return None
    return match.group("base").strip(), int(match.group("n"))


# A disc, disk or side tag anywhere in a name: "(Disc 2)", "(Disk 2 of 3)",
# "(Disk 1 Side B)", "(Side A)", "(Disk 3 (Boot))", "(Disk 1 Intro)".  Tags
# that only mention a disk ("(Disk Writer)", "(Magic Disk 12)") don't count.
_PART_RE = re.compile(
    r"\s*\(\s*(?:"
    r"Dis[ck]\s*(?P<n>\d+)(?:\s*of\s*\d+)?(?:\s*Side\s*(?P<side>[A-Z]|\d+)\b)?"
    r"|Side\s*(?P<only>[A-Z]|\d+)\b"
    r")[^()]*(?:\([^()]*\)[^()]*)*\)",
    re.IGNORECASE,
)


@dataclass
class DiscPart:
    """What :func:`disc_part` reads from a game name."""
    base: str      # the name without its disc/disk/side tags
    label: str     # those tags' text, e.g. "Disk 1 Side B"
    number: int    # disc/disk number (0 when only a side is named)
    side: str      # side letter or number ("" when none)


def disc_part(name: str) -> Optional[DiscPart]:
    """Split a game or file name into the game and its disc, disk or side.

    ``"Game (USA) (Disc 2)"`` → base ``"Game (USA)"``, label ``"Disc 2"``;
    ``"Game (Disk 1 of 2)(Side B)"`` → base ``"Game"``, label
    ``"Disk 1 of 2 Side B"``.  None when the name has no such tag.
    """
    labels: list[str] = []
    number = 0
    side = ""
    for match in _PART_RE.finditer(name):
        labels.append(" ".join(match.group(0).strip()[1:-1].split()))
        if match.group("n") and not number:
            number = int(match.group("n"))
        side = side or (match.group("side") or match.group("only") or "").upper()
    if not labels:
        return None
    base = " ".join(_PART_RE.sub("", name).split())
    if not base:
        return None
    return DiscPart(base, " ".join(labels), number, side)


@dataclass
class DiscIssue:
    # "missing-disc" | "missing-m3u-target" | "playlist-references-missing"
    # | "sheet-missing-file" | "sheet-name-case" | "sheet-unquoted-name"
    # | "sheet-track-count" | "sheet-track-past-end" | "sheet-unreadable"
    kind: str
    location: Path   # folder or file the issue lives in
    detail: str
    level: str = "warn"  # "fail" | "warn"


@dataclass
class PerDiscGame:
    """One game a wheel lists once per disc, disk or side."""
    base: str
    entries: list[str]          # the wheel's names for it, lowest disc first
    parts: list[str]            # each entry's disc label, in the same order
    playlist: str = ""          # an .m3u in the wheel's folders that plays the later ones


@dataclass
class DiscReport:
    system: str
    issues: list[DiscIssue] = field(default_factory=list)
    games_checked: int = 0
    playlists_checked: int = 0
    sheets_checked: int = 0
    per_disc: list[PerDiscGame] = field(default_factory=list)
    one_entry_hint: str = ""


def _iter_disc_folders(roms_dir: Path) -> Iterable[Path]:
    """Yield every directory we'll inspect.

    For multi-disc systems users typically restructure into per-game folders
    (see ``organize.py``). We also walk top-level files in case the layout
    is still flat.
    """
    yield roms_dir
    for entry in roms_dir.iterdir():
        if entry.is_dir():
            yield entry


def _check_disc_completeness(folders: Iterable[Path], report: DiscReport) -> None:
    """Report the numbers missing below each game's highest disc.

    *folders* are all of one wheel's: a game's discs may each be in a folder
    of their own, so a disc counts as there wherever it is.  ``curate``'s
    ``_retired`` folders don't count, as the wheel no longer plays those.
    """
    found: dict[str, dict[Path, set[int]]] = defaultdict(lambda: defaultdict(set))
    titles: dict[str, str] = {}
    for folder in folders:
        if folder.name == _RETIRED_FOLDER:
            continue
        for entry in folder.iterdir():
            if not entry.is_file() or entry.suffix.lower() not in _DISC_EXTS:
                continue
            identity = disc_identity(entry.stem)
            if identity is None:
                continue
            base, number = identity
            titles.setdefault(base.casefold(), base)
            found[base.casefold()][folder].add(number)

    for key, by_folder in found.items():
        report.games_checked += 1
        discs = sorted(set().union(*by_folder.values()))
        missing = [n for n in range(1, discs[-1] + 1) if n not in discs]
        if missing:
            report.issues.append(DiscIssue(
                kind="missing-disc",
                # the folder with the game's highest disc, the one that shows the gap
                location=max(by_folder, key=lambda f: max(by_folder[f])),
                detail=(
                    f"{titles[key]}: have discs {discs}, missing "
                    f"{missing}"
                ),
            ))


def _playlist_lines(playlist: Path) -> list[str]:
    """The file lines of an ``.m3u`` (blank and ``#`` lines left out), read
    as UTF-8 or the Windows code page.  Raises OSError when unreadable."""
    return [
        ln.strip() for ln in read_windows_text(playlist).splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]


def _check_m3u(playlist: Path, report: DiscReport) -> None:
    report.playlists_checked += 1
    try:
        lines = _playlist_lines(playlist)
    except OSError as e:
        report.issues.append(DiscIssue(
            kind="missing-m3u-target",
            location=playlist,
            detail=f"could not read playlist: {e}",
            level="fail",
        ))
        return

    missing: list[str] = []
    for line in lines:
        target = (playlist.parent / line).resolve()
        if not target.exists():
            missing.append(line)
    if missing:
        report.issues.append(DiscIssue(
            kind="playlist-references-missing",
            location=playlist,
            detail=f"missing {len(missing)} referenced file(s): "
                   + ", ".join(missing[:5])
                   + ("…" if len(missing) > 5 else ""),
            level="fail",
        ))


# ─── Disc sheets (.cue / .gdi) ──────────────────────────────────────────────

_CUE_FILE_TYPES = {"BINARY", "MOTOROLA", "AIFF", "WAVE", "MP3", "OGG", "FLAC"}
# File types whose bytes are the disc's sectors, so a track's start can be
# measured against the file's size.
_RAW_FILE_TYPES = {"BINARY", "MOTOROLA"}
_SECTOR_BYTES = {
    "AUDIO": 2352, "CDG": 2448,
    "MODE1/2048": 2048, "MODE1/2352": 2352,
    "MODE2/2048": 2048, "MODE2/2324": 2324, "MODE2/2336": 2336, "MODE2/2352": 2352,
    "CDI/2336": 2336, "CDI/2352": 2352,
}
_CUE_LINE_RE = re.compile(r"^\s*(FILE|TRACK|INDEX)\s+(.*?)\s*$", re.IGNORECASE)
_CUE_INDEX_RE = re.compile(r"^(\d+)\s+(\d+):(\d+):(\d+)$")
_GDI_TRACK_RE = re.compile(
    r'^(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(?:"([^"]*)"|(\S+))\s+(-?\d+)$')
_TRACK_NO_RE = re.compile(r"(?:^|[\s(_-])track\s*0*(\d+)", re.IGNORECASE)


class _Names:
    """Folder listings for case-insensitive lookups, each folder listed once."""

    def __init__(self) -> None:
        self._folders: dict[str, dict[str, str]] = {}

    def listing(self, folder: Path) -> dict[str, str]:
        """``{casefolded name: name on disk}`` of *folder* (empty when unreadable)."""
        key = os.path.normcase(str(folder))
        if key not in self._folders:
            names: dict[str, str] = {}
            try:
                with os.scandir(folder) as it:
                    for entry in it:
                        names.setdefault(entry.name.casefold(), entry.name)
            except OSError:
                pass
            self._folders[key] = names
        return self._folders[key]

    def real_name(self, path: Path) -> Optional[str]:
        """The name *path* has on disk, whatever its case, or None."""
        return self.listing(path.parent).get(path.name.casefold())


def sheet_target(sheet: Path, name: str) -> Path:
    """The file a sheet or playlist line names: relative to the sheet's folder
    (``\\`` or ``/`` separators), or as written when absolute."""
    pure = PureWindowsPath(name)
    if pure.drive or pure.root:
        return Path(name)
    parts = [p for p in pure.parts if p not in ("", ".")]
    return sheet.parent.joinpath(*parts) if parts else sheet.parent / name


def _split_file_arg(rest: str) -> tuple[str, str, bool]:
    """A ``FILE`` line's arguments → (file name, file type, unquoted name with a space)."""
    rest = rest.strip()
    if rest.startswith('"'):
        end = rest.find('"', 1)
        if end < 0:
            return rest[1:].strip(), "", False
        return rest[1:end], rest[end + 1:].strip().upper(), False
    parts = rest.rsplit(None, 1)
    if len(parts) == 2 and parts[1].upper() in _CUE_FILE_TYPES:
        name, kind = parts[0].strip(), parts[1].upper()
    else:
        name, kind = rest, ""
    return name, kind, any(c.isspace() for c in name)


def _track_no(name: str) -> Optional[int]:
    match = _TRACK_NO_RE.search(os.path.splitext(name)[0])
    return int(match.group(1)) if match else None


def _renamed_guess(sheet: Path, missing: str, referenced: set[str], names: _Names) -> Optional[str]:
    """The one file beside *sheet* that a missing name most likely means
    (the sheet or its file was renamed), or None when there isn't just one."""
    ext = os.path.splitext(missing)[1].casefold()
    if not ext:
        return None
    pool = [
        real for low, real in sorted(names.listing(sheet.parent).items())
        if os.path.splitext(low)[1] == ext and low not in referenced
    ]
    number = _track_no(missing)
    if number is not None:
        pool = [n for n in pool if _track_no(n) == number]
    if len(pool) > 1:
        stem = sheet.stem.casefold()
        pool = [n for n in pool if n.casefold().startswith(stem)]
    return pool[0] if len(pool) == 1 else None


def _check_named_file(
    sheet: Path, name: str, unquoted: bool, referenced: set[str],
    names: _Names, report: DiscReport, what: str,
) -> Optional[Path]:
    """Report a sheet line's file that isn't there, or is named only in
    another case or without quotes.  Returns the file when it is there."""
    target = sheet_target(sheet, name)
    real = names.real_name(target)
    if real is None:
        detail = f'{what} "{name}" is not there'
        guess = _renamed_guess(sheet, name, referenced, names)
        if guess:
            detail += f'; "{guess}" is: was one of them renamed? Correct the line'
        report.issues.append(DiscIssue("sheet-missing-file", sheet, detail, "fail"))
        return None
    if unquoted:
        report.issues.append(DiscIssue(
            "sheet-unquoted-name", sheet,
            f'{what} {name} has spaces but no quotes: tools that read the sheet word by '
            f'word (chdman) take only "{name.split()[0]}". Put the name in double quotes',
            "warn",
        ))
    if real != target.name:
        report.issues.append(DiscIssue(
            "sheet-name-case", sheet,
            f'{what} "{name}" is "{real}" on disk: Windows finds it, a file system '
            "that tells case apart (Linux, macOS) doesn't. Match the case",
            "warn",
        ))
    return target.with_name(real)


@dataclass
class _CueTrack:
    number: int
    mode: str
    indexes: list[tuple[int, int]] = field(default_factory=list)  # (index, frame)


@dataclass
class _CueFile:
    name: str
    kind: str
    unquoted: bool
    tracks: list[_CueTrack] = field(default_factory=list)


def _tracks_past_end(cue_file: _CueFile, size: int) -> list[int]:
    """Tracks of a raw ``FILE`` whose ``INDEX 01`` lies at or past the end of
    its *size* bytes.  Sectors between two indexes have the size of the
    earlier index's track mode.  Empty when a mode is unknown or the indexes
    aren't in order (nothing safe to measure)."""
    past: list[int] = []
    offset = 0
    previous: Optional[tuple[int, int]] = None  # (frame, sector bytes)
    for track in cue_file.tracks:
        sector = _SECTOR_BYTES.get(track.mode)
        if sector is None:
            return []
        for index, frame in track.indexes:
            if previous is None:
                offset = frame * sector
            else:
                if frame < previous[0]:
                    return []
                offset += (frame - previous[0]) * previous[1]
            previous = (frame, sector)
            if index == 1 and offset >= size and track.number not in past:
                past.append(track.number)
    return past


def _check_cue(sheet: Path, report: DiscReport, names: _Names) -> None:
    report.sheets_checked += 1
    try:
        text = read_windows_text(sheet)
    except OSError as e:
        report.issues.append(DiscIssue("sheet-unreadable", sheet, f"could not read: {e}", "fail"))
        return
    files: list[_CueFile] = []
    for line in text.splitlines():
        match = _CUE_LINE_RE.match(line)
        if match is None:
            continue
        word, rest = match.group(1).upper(), match.group(2)
        if word == "FILE":
            files.append(_CueFile(*_split_file_arg(rest)))
        elif word == "TRACK" and files:
            parts = rest.split()
            number = int(parts[0]) if parts and parts[0].isdigit() else 0
            files[-1].tracks.append(_CueTrack(number, parts[1].upper() if len(parts) > 1 else ""))
        elif word == "INDEX" and files and files[-1].tracks:
            index = _CUE_INDEX_RE.match(rest)
            if index is not None:
                n, mm, ss, ff = (int(g) for g in index.groups())
                files[-1].tracks[-1].indexes.append((n, (mm * 60 + ss) * 75 + ff))
    if not files or not any(f.name for f in files):
        report.issues.append(DiscIssue(
            "sheet-unreadable", sheet, "has no FILE line naming the disc image", "fail"))
        return
    referenced = {PureWindowsPath(f.name).name.casefold() for f in files if f.name}
    for cue_file in files:
        if not cue_file.name:
            continue
        found = _check_named_file(
            sheet, cue_file.name, cue_file.unquoted, referenced, names, report, "FILE")
        if found is None or cue_file.kind not in _RAW_FILE_TYPES:
            continue
        try:
            size = found.stat().st_size
        except OSError:
            continue
        past = _tracks_past_end(cue_file, size)
        if past:
            which = ", ".join(str(n) for n in past)
            report.issues.append(DiscIssue(
                "sheet-track-past-end", sheet,
                f'track {which} start(s) past the end of "{cue_file.name}" ({size:,} bytes): '
                "the dump is cut short, so those tracks (often CD music) are missing. "
                "Only a complete dump fixes it",
                "warn",
            ))


def _check_gdi(sheet: Path, report: DiscReport, names: _Names) -> None:
    report.sheets_checked += 1
    try:
        lines = [ln.strip() for ln in read_windows_text(sheet).splitlines() if ln.strip()]
    except OSError as e:
        report.issues.append(DiscIssue("sheet-unreadable", sheet, f"could not read: {e}", "fail"))
        return
    first = lines[0].split() if lines else []
    if not first or not first[0].isdigit():
        report.issues.append(DiscIssue(
            "sheet-unreadable", sheet, "the first line should be the number of tracks", "fail"))
        return
    declared = int(first[0])
    tracks: list[tuple[str, bool]] = []  # (file name, unquoted with a space)
    for line in lines[1:]:
        match = _GDI_TRACK_RE.match(line)
        if match is not None:
            tracks.append((match.group(5) if match.group(5) is not None else match.group(6), False))
            continue
        words = line.split()
        if (len(words) > 6 and all(w.isdigit() for w in words[:4])
                and words[-1].lstrip("-").isdigit()):
            tracks.append((" ".join(words[4:-1]), True))
            continue
        report.issues.append(DiscIssue(
            "sheet-unreadable", sheet, f'"{line}" is not a track line '
            "(number, start sector, type, sector size, file, offset)", "fail"))
    if len(tracks) != declared:
        report.issues.append(DiscIssue(
            "sheet-track-count", sheet,
            f"its first line says {declared} track(s), but it lists {len(tracks)}", "fail"))
    referenced = {PureWindowsPath(name).name.casefold() for name, _u in tracks}
    for name, unquoted in tracks:
        _check_named_file(sheet, name, unquoted, referenced, names, report, "track file")


# ─── Wheels that list each disc as its own game ─────────────────────────────

def _disc_key(folder: Path, stem: str) -> str:
    """Case-insensitive key for the game file ``<folder>\\<stem>.<any extension>``."""
    return os.path.normcase(os.path.normpath(os.path.join(str(folder), stem))).casefold()


def _playlist_map(playlists: Iterable[Path], launchable: Optional[set[str]] = None) -> dict[str, Path]:
    """:func:`_disc_key` of every disc an ``.m3u`` plays as part of another
    game → that playlist.

    A playlist's boot disc is the game itself, so it isn't in the map: the
    file named like the playlist (``Game (Disc 1).m3u`` plays
    ``Game (Disc 1).chd``), else, when the playlist isn't a game file of the
    wheel (*launchable*, a set of ``os.path.normcase`` paths; a module may
    write it at each start), the disc with the lowest number.  A playlist the
    wheel starts as its own game (``Game.m3u``) leaves none of its discs out.
    """
    launchable = launchable or set()
    listed: dict[str, Path] = {}
    for playlist in playlists:
        try:
            lines = _playlist_lines(playlist)
        except OSError:
            continue
        targets = [sheet_target(playlist, line) for line in lines]
        stems = [os.path.splitext(t.name)[0] for t in targets]
        keys = [_disc_key(t.parent, stem) for t, stem in zip(targets, stems)]
        if not keys:
            continue
        own = _disc_key(playlist.parent, os.path.splitext(playlist.name)[0])
        if own in keys or os.path.normcase(str(playlist)) in launchable:
            boot = own
        else:
            numbers = []
            for i, stem in enumerate(stems):
                part = disc_part(stem)
                number = part.number if part is not None else 0
                numbers.append((number == 0, number, i))
            boot = keys[min(numbers)[2]]
        for key in keys:
            if key != boot:
                listed.setdefault(key, playlist)
    return listed


SHEET_EXTENSIONS = (".cue", ".gdi", ".m3u", ".ccd", ".mds")
# CloneCD and Alcohol 120% sheets name no files: their data sits beside them
# under the same name.
_SIBLING_DATA = {".ccd": (".img", ".sub"), ".mds": (".mdf",)}


def _names_in(sheet: Path) -> list[str]:
    """The files *sheet* names, as it writes them; none when it can't be read."""
    ext = sheet.suffix.lower()
    if ext in _SIBLING_DATA:
        return [sheet.stem + data_ext for data_ext in _SIBLING_DATA[ext]]
    names: list[str] = []
    try:
        text = read_windows_text(sheet)
    except OSError:
        return []
    if ext == ".cue":
        for line in text.splitlines():
            match = _CUE_LINE_RE.match(line)
            if match is not None and match.group(1).upper() == "FILE":
                names.append(_split_file_arg(match.group(2))[0])
    elif ext == ".gdi":
        for line in text.splitlines()[1:]:
            match = _GDI_TRACK_RE.match(line.strip())
            if match is not None:
                names.append(match.group(5) if match.group(5) is not None else match.group(6))
    elif ext == ".m3u":
        names = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    return [name for name in names if name]


def sheet_is_whole(sheet: Path) -> bool:
    """Whether every file *sheet* needs is there, in its own folder or elsewhere."""
    names = _names_in(sheet)
    if sheet.suffix.lower() == ".ccd":
        names = names[:1]       # not every disc has a .sub
    return bool(names) and all(sheet_target(sheet, name).is_file() for name in names)


def sheet_parts(sheet: Path) -> list[Path]:
    """The files a disc sheet or playlist is made of: the tracks a ``.cue`` or
    ``.gdi`` names, the discs an ``.m3u`` lists, or the same-named data files of
    a ``.ccd`` / ``.mds``. Only files in the sheet's own folder that exist; an
    unreadable sheet has none.

    These are parts of the sheet's game, never games of their own: listing,
    curating or de-duplicating them as separate games breaks the disc.
    """
    out: list[Path] = []
    folder = os.path.normcase(str(sheet.parent))
    for name in _names_in(sheet):
        target = sheet_target(sheet, name)
        if (os.path.normcase(str(target.parent)) == folder and target.is_file()
                and target.name.lower() != sheet.name.lower() and target not in out):
            out.append(target)
    return out


# The file name on a line of each sheet that names files: group 1 in quotes,
# group 2 without.
_SHEET_NAME_RES = {
    ".cue": re.compile(
        r'\ufeff?\s*FILE\s+(?:"([^"]*)"|([^"\s].*?)(?=(?:\s+(?:'
        + "|".join(sorted(_CUE_FILE_TYPES)) + r"))?\s*$))", re.IGNORECASE),
    ".gdi": re.compile(r'\s*\d+\s+\d+\s+\d+\s+\d+\s+(?:"([^"]*)"|([^"\s].*?))\s+-?\d+\s*$'),
    # A playlist line can give the disc a label: "Game (Disk 1).adf|Disk 1".
    ".m3u": re.compile(r"\ufeff?\s*()([^#|\s][^|]*?)\s*(?:\||$)"),
}


def rename_in_sheet(text: str, ext: str, new_name: Callable[[str], Optional[str]]) -> str:
    """*text* of a sheet with every file name that *new_name* has another one
    for replaced (it returns None for the rest).  All else stays as it is."""
    pattern = _SHEET_NAME_RES.get(ext.lower())
    if pattern is None:
        return text
    lines = text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        match = pattern.match(line)
        if match is None:
            continue
        group = 2 if match.group(2) is not None else 1
        new = new_name(match.group(group))
        if new is None:
            continue
        if group == 2 and ext.lower() != ".m3u" and any(c.isspace() for c in new):
            new = f'"{new}"'
        lines[i] = line[:match.start(group)] + new + line[match.end(group):]
    return "".join(lines)


def _m3u_files(folder: Path) -> list[Path]:
    try:
        with os.scandir(folder) as it:
            return sorted(
                Path(e.path) for e in it
                if e.name.lower().endswith(".m3u") and e.is_file()
            )
    except OSError:
        return []


def split_playlist_discs(entries: list, rom_paths: Iterable[Path] = ()) -> tuple[list, list]:
    """Split ``update-db`` candidates (audit entries with ``rom_name`` and
    ``rom_path``) into ``(to add, [(entry, playlist), ...])``: a later disc an
    ``.m3u`` in its folder plays as part of another game is left out.
    *rom_paths* are every game file the wheel has, so a playlist the wheel
    starts itself is known (see :func:`_playlist_map`)."""
    folders: list[Path] = []
    for entry in entries:
        if entry.rom_path is None:
            continue
        parent = entry.rom_path.parent
        candidates = [parent]
        if parent.name.casefold() == entry.rom_name.casefold():
            candidates.append(parent.parent)  # <folder>\<game>\<game>.<ext>
        for folder in candidates:
            if folder not in folders:
                folders.append(folder)
    playlists = [p for folder in folders for p in _m3u_files(folder)]
    if not playlists:
        return list(entries), []
    listed = _playlist_map(playlists, {os.path.normcase(str(p)) for p in rom_paths})
    keep: list = []
    skipped: list = []
    for entry in entries:
        playlist = (listed.get(_disc_key(entry.rom_path.parent, entry.rom_name))
                    if entry.rom_path is not None else None)
        if playlist is None:
            keep.append(entry)
        else:
            skipped.append((entry, playlist))
    return keep, skipped


def _per_disc_games(names: Iterable[str], listed_stems: dict[str, str]) -> list[PerDiscGame]:
    """Games the wheel lists more than once, one entry per disc, disk or side."""
    groups: dict[str, list[tuple[DiscPart, str]]] = defaultdict(list)
    for name in names:
        part = disc_part(name)
        if part is not None:
            groups[part.base.casefold()].append((part, name))
    out: list[PerDiscGame] = []
    for members in groups.values():
        if len(members) < 2:
            continue
        members.sort(key=lambda m: (m[0].number, m[0].side, m[1].casefold()))
        playlist = next((listed_stems[n.casefold()] for _p, n in members
                         if n.casefold() in listed_stems), "")
        out.append(PerDiscGame(
            base=members[0][0].base,
            entries=[n for _p, n in members],
            parts=[p.label for p, _n in members],
            playlist=playlist,
        ))
    out.sort(key=lambda g: g.base.casefold())
    return out


def _one_entry_hint(system_name: str, rom_index) -> str:
    """How to show each game once on this wheel, by what its emulator takes."""
    look = rom_index.look if rom_index is not None else None
    src = look.source(system_name) if look is not None else None
    emulator = src.emulator if src is not None and src.emulator else ""
    keep_split = ("Leave games whose discs each start on their own (compilations, a second "
                  "scenario) as they are.")
    if src is not None and "m3u" in src.exts:
        return (f"{emulator or 'The emulator'} starts .m3u playlists on this wheel (m3u is in "
                "its Rom_Extension): list each game's discs in one .m3u named like the entry you "
                "keep, then remove the other entries (spindoctor game remove). " + keep_split)
    return ("To show each game once, keep the boot disc's entry and change discs from "
            f"RocketLauncher's Pause menu, or, if {emulator or 'the emulator'} takes .m3u "
            "playlists (DuckStation and RetroArch's disc cores do), list each game's discs in one "
            ".m3u named like the entry you keep and put m3u first in its Rom_Extension. "
            + keep_split)


# ─── Where a wheel's games are ──────────────────────────────────────────────

def wheel_rom_folders(system_name: str, config: Config, rom_index=None) -> list[Path]:
    """Folders that hold *system_name*'s game files.

    RocketLauncher's ``Rom_Path`` folders for the wheel when RocketLauncher
    is configured and sets one, leaving out a folder other wheels share
    unless it is named after this wheel (as ``audit`` does); otherwise
    ``<roms_dir>/<system>``.
    """
    if rom_index is None:
        from .audit import RomPathIndex
        rom_index = RomPathIndex(config)
    look = rom_index.look
    src = look.source(system_name) if look is not None else None
    if src is not None and src.folders:
        folders: list[Path] = []
        for _element, folder in src.folders:
            if folder is None or folder in folders:
                continue
            others = [s for s in rom_index.users(folder) if s.lower() != system_name.lower()]
            if others and folder.name.lower() != system_name.lower():
                continue
            folders.append(folder)
        return [f for f in folders if f.is_dir()]
    if not config.roms_dir:
        return []
    legacy = Path(config.roms_dir) / system_name
    return [legacy] if legacy.is_dir() else []


def check_discs(system_name: str, config: Config, rom_index=None) -> DiscReport:
    """Validate multi-disc layout, playlists and disc sheets for *system_name*,
    and list the games its wheel shows once per disc.

    *rom_index* (:class:`spindoctor.audit.RomPathIndex`) is shared across
    wheels in one run, so each RocketLauncher settings file is read once.
    """
    report = DiscReport(system=system_name)
    if rom_index is None:
        from .audit import RomPathIndex
        rom_index = RomPathIndex(config)
    folders = wheel_rom_folders(system_name, config, rom_index)

    playlists: list[Path] = []
    sheets: list[Path] = []
    _check_disc_completeness([f for root in folders for f in _iter_disc_folders(root)], report)
    for root in folders:
        for dirpath, _dirs, files in os.walk(root):
            for name in files:
                ext = os.path.splitext(name)[1].lower()
                if ext in (".m3u", ".cue", ".gdi"):
                    (playlists if ext == ".m3u" else sheets).append(Path(dirpath) / name)

    for playlist in sorted(playlists):
        _check_m3u(playlist, report)

    names = _Names()
    for sheet in sorted(sheets):
        if sheet.suffix.lower() == ".cue":
            _check_cue(sheet, report, names)
        else:
            _check_gdi(sheet, report, names)

    if config.hyperspin_dir:
        if find_database(system_name, config.databases_dir) is not None:
            try:
                games = list(load_database(system_name, config.databases_dir).games())
            except Exception:  # noqa: BLE001 — database integrity is doctor's job
                games = []
            # later discs a playlist plays, by file name → that playlist's name
            listed_stems = {
                os.path.basename(key): playlist.name
                for key, playlist in _playlist_map(sorted(playlists)).items()
            }
            report.per_disc = _per_disc_games(games, listed_stems)
            if report.per_disc:
                report.one_entry_hint = _one_entry_hint(system_name, rom_index)
    return report
