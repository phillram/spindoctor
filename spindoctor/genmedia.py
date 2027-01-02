"""Make the media a wheel is missing: ``spindoctor generate-media``.

What is missing is judged the way HyperSpin looks for it, per wheel:

* the wheel picture is ``Media\\<System>\\Images\\Wheel\\<game>.png``; with
  ``[filters] wheels_only=true`` a game without one isn't on the wheel at all;
* the video is ``<game>.mp4`` / ``.flv`` in ``Media\\<System>\\Video``, or only
  in the folder ``[video defaults] path=`` names.  A ``<game>.png`` there is a
  still that HyperSpin shows where the video would play, so that is where a
  screenshot goes.  Theme slots (Artwork1-4) hold boxes, cartridges or discs,
  and differ per wheel;
* with ``[themes] use_parent_vids=true`` a clone without a video plays its
  parent's, so it isn't missing one (and a stand-in would hide that video);
* with no video at all HyperSpin plays its own ``Media\\Frontend\\Video\\No
  Video.flv``;
* a game on several disks, sides or tapes is one entry per part ("(Disk 2)",
  "(Side B)"), and only its first boots into the game: a later part booted
  alone shows "FILE NOT FOUND" or garbage.  Such a part can take the first
  part's video instead (``WheelState.from_part``), copied into staging like
  anything made.

Nothing is written to the media folders until it is *put in*.  Everything made
lands in a staging folder of its own with a ``review.html`` to look at;
:func:`put_in` then fills only the places that are still empty, through
``media-scan``'s import, so its undo manifest covers it.

RocketLauncher's launch screens (its fade layers, :mod:`spindoctor.launchscreen`)
are staged the same way, under ``RocketLauncher\\Fade``, and put into
RocketLauncher's own ``Media\\Fade`` folder.

Works without internet: no scraper, artwork service or AI is involved.
Recording games is :mod:`spindoctor.gamecapture`; drawing is
:mod:`spindoctor.titleart`.
"""
from __future__ import annotations

import fnmatch
import html
import json
import os
import re
import shutil
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Optional

from . import clips, launchscreen, mediafiles, placeholders, titleart
from ._undo import checkpoint
from ._utils import atomic_write_bytes, is_within, unique_path, win_safe_stem
from .config import CONFIG_DIR, Config
from .database import load_database
from .health import _HS_VIDEO_EXTS, _HS_WHEEL_ART_EXTS, _NOT_IN_FILE_NAMES
from .rl_rom_paths import _raw_game_names
from .rocketlauncher import _read_rl_ini
from .romutils import normalize

STILL_EXTS = (".png", ".jpg", ".jpeg")
STAGE_FILE = "stage.json"
REVIEW_FILE = "review.html"
STAGE_DIR_NAME = "generated-media"

FRONTEND = "Frontend"                   # the pseudo-system of HyperSpin's own No Video clip
NO_VIDEO_FILE = "No Video.flv"
NO_VIDEO_TEXT = "No video found"
NO_SCREENSHOT_TEXT = "No screenshot found"

#: What a staged file is.  The first three stand in for missing media.
STANDIN_KINDS = ("drawn", "clip", "picture")

#: ``StageItem.media`` of a layer of a RocketLauncher launch screen, and its kind.
LAUNCH = "launch"
LAUNCH_KIND = "made"


class GenMediaError(ValueError):
    """The request can't be carried out (unknown wheel, nothing to put in)."""


# ─── what is missing ──────────────────────────────────────────────────────────

@dataclass
class GameState:
    system: str
    name: str               # as written in the wheel's database
    title: str              # what a picture says
    stem: str               # its media files' name
    clone_of: str = ""
    year: str = ""
    manufacturer: str = ""
    wheel: str = "no"       # "yes", "drawn" (a title SpinDoctor drew), "broken" or "no"
    video: str = "no"       # "yes", "parent", "still", "placeholder", "broken" or "no"
    hidden: bool = False    # not on the wheel, because it has no wheel picture
    #: "wheel" / "video": ``(file name, what it holds)`` of the file there that
    #: holds no picture or video ("broken": an empty file, a scraper's NOMEDIA text).
    broken: dict[str, tuple[str, str]] = field(default_factory=dict)
    #: ``video == "still"``: the file names of its stills in the video place
    #: (``<game>.png``, not stand-ins), which a video put in with --overwrite replaces.
    stills: list[str] = field(default_factory=list)


@dataclass
class WheelState:
    system: str
    games: list[GameState] = field(default_factory=list)
    wheel_dir: Path = Path()
    video_dir: Path = Path()
    wheels_only: bool = False
    problem: str = ""           # why nothing can be made for this wheel
    video_problem: str = ""     # why no video or still can be put in
    #: Later disks, sides and tapes by name: the first part of the same game
    #: with a video or still, which they can take (:func:`link_parts`).
    parts: dict[str, GameState] = field(default_factory=dict)

    def from_part(self, game: GameState) -> Optional[GameState]:
        """The part whose video (or still) *game*, a later part, can take."""
        return self.parts.get(game.name)

    def count(self, **want: str) -> int:
        return sum(1 for g in self.games
                   if all(getattr(g, key) == value for key, value in want.items()))

    @property
    def hidden(self) -> int:
        return sum(1 for g in self.games if g.hidden)


def _files(folder: Path, exts: tuple[str, ...], empty: bool = False) -> dict[str, list[Path]]:
    """The non-empty files in *folder* ending in one of *exts*, by lower-case stem;
    with *empty*, the empty ones too, for callers that judge what a file holds."""
    out: dict[str, list[Path]] = {}
    try:
        with os.scandir(folder) as entries:
            for e in entries:
                stem, ext = os.path.splitext(e.name)
                if ext.lower() not in exts:
                    continue
                try:
                    if e.is_file() and (empty or e.stat().st_size > 0):
                        out.setdefault(stem.lower(), []).append(Path(e.path))
                except OSError:
                    continue
    except OSError:
        pass
    return out


def media_stem(name: str) -> str:
    """The file name HyperSpin looks for: the name as written, without the
    characters no file name can have."""
    return name if _NOT_IN_FILE_NAMES.isdisjoint(name) else win_safe_stem(name)


def wheel_state(config: Config, system: str) -> WheelState:
    """What every game HyperSpin lists on *system*'s wheel has and lacks."""
    hs_dir = Path(config.hyperspin_dir)
    state = WheelState(system, wheel_dir=config.media_dir / system / "Images" / "Wheel",
                       video_dir=config.media_dir / system / "Video")
    try:
        entries = load_database(system, config.databases_dir).games()
    except Exception as exc:  # noqa: BLE001 - doctor reports broken databases
        state.problem = f"its database can't be read: {exc}"
        return state
    if not entries:
        state.problem = "its database is missing or lists no games"
        return state
    ini = _read_rl_ini(hs_dir / "Settings" / f"{system}.ini")

    def on(section: str, key: str) -> bool:
        return ini.get(section, {}).get(key, "").strip().lower() == "true"

    state.wheels_only = on("filters", "wheels_only")
    parents_only = on("filters", "parents_only")
    parent_videos = on("themes", "use_parent_vids")
    redirect = ini.get("video defaults", {}).get("path", "").strip().strip('"').strip()
    if redirect:
        state.video_dir = Path(redirect)
        if not Path(redirect).is_dir():
            state.video_problem = (f"HyperSpin reads its videos from {redirect}, which doesn't exist "
                                   f"([video defaults] path= in Settings\\{system}.ini)")
        elif not Path(redirect).is_absolute():
            state.video_problem = (f"HyperSpin reads its videos from a relative path, {redirect} "
                                   f"([video defaults] path= in Settings\\{system}.ini)")
    index = placeholders.PlaceholderIndex()
    # An empty file is media to HyperSpin, which finds it by name and shows
    # nothing: `broken` below, not a place another name's file can fill.
    art = _files(state.wheel_dir, _HS_WHEEL_ART_EXTS, empty=True)
    videos = _files(state.video_dir, _HS_VIDEO_EXTS, empty=True) if not state.video_problem else {}
    stills = _files(state.video_dir, STILL_EXTS, empty=True) if not state.video_problem else {}
    looked: dict[Path, mediafiles.FileCheck] = {}

    def look(p: Path) -> mediafiles.FileCheck:
        """What *p* holds, read once (only the first bytes)."""
        if p not in looked:
            looked[p] = mediafiles.check_file(p)
        return looked[p]

    def real(paths: Optional[list[Path]]) -> bool:
        return any(not index.is_placeholder(p) and look(p).counts for p in paths or ())

    def broken(paths: Optional[list[Path]]) -> Optional[tuple[str, str]]:
        """``(name, what it holds)`` of the first of *paths* that holds no
        picture or video (HyperSpin shows nothing for it), or None."""
        for p in paths or ():
            if not look(p).counts:
                return p.name, look(p).problem
        return None

    raw = _raw_game_names(system, config.databases_dir)
    described: list[str] = []
    for key, e in entries.items():
        clone = (e.cloneof or "").strip()
        is_clone = bool(clone) and clone.lower() != key.lower()
        if e.enabled == "No" or (parents_only and is_clone) or config.is_ignored(key, system):
            continue
        name = raw.get(key, key)
        game = GameState(system, name, titleart.display_title(e.description or "", key), media_stem(name),
                         clone if is_clone else "", (e.year or "").strip(), (e.manufacturer or "").strip())
        low = game.stem.lower()
        if art.get(low):
            bad = broken(art[low])
            game.wheel = "yes" if real(art[low]) else "broken" if bad else "drawn"
            if game.wheel == "broken":
                game.broken["wheel"] = bad
        # HyperSpin plays a video file before a still, and a game's own file
        # before its parent's video, even when that file holds nothing.
        bad = broken(videos.get(low)) or broken(stills.get(low))
        if real(videos.get(low)):
            game.video = "yes"
        elif broken(videos.get(low)):
            game.video = "broken"
        elif real(stills.get(low)):
            game.video = "still"
            game.stills = sorted(p.name for p in stills[low] if not index.is_placeholder(p) and look(p).counts)
        elif bad:
            game.video = "broken"
        elif parent_videos and is_clone and (real(videos.get(media_stem(clone).lower()))
                                             or real(stills.get(media_stem(clone).lower()))):
            game.video = "parent"
        elif videos.get(low) or stills.get(low):
            game.video = "placeholder"
        if game.video == "broken":
            game.broken["video"] = bad
        game.hidden = state.wheels_only and game.wheel == "no"
        state.games.append(game)
        described.append(e.description or "")
    # Different games with one title (two makers' "Electronic Football") get
    # titles that tell them apart, so their drawn pictures do too.
    same: dict[str, list[int]] = {}
    for i, game in enumerate(state.games):
        same.setdefault(game.title.lower(), []).append(i)
    for group in (g for g in same.values() if len(g) > 1):
        titles = titleart.tell_apart([described[i] for i in group], state.games[group[0]].title)
        for i, title in zip(group, titles):
            state.games[i].title = title
    state.parts = link_parts(state.games)
    if not state.games:
        state.problem = "HyperSpin lists no games on it"
    return state


def resolve_wheels(config: Config, systems: Iterable[str] = (), all_systems: bool = False) -> list[str]:
    """Wheel names for ``--system`` / ``--all``.  ``--all`` is every wheel
    switched on in the Main Menu except SpinDoctor's own Custom Wheels, whose
    media is copied from the games' own wheels."""
    from ._wheels import synthetic_names
    from .health import _hidden_main_menu_wheels, _main_menu_wheels

    mm = config.databases_dir / "Main Menu" / "Main Menu.xml"
    menu = _main_menu_wheels(mm)
    synthetic = {s.lower() for s in synthetic_names(config)}
    if all_systems:
        hidden = _hidden_main_menu_wheels(mm)
        wheels = [w for w in menu if w not in hidden and w.lower() not in synthetic]
        if not wheels:
            raise GenMediaError("No wheels found in HyperSpin's Main Menu.xml. Check hyperspin_dir.")
        return wheels
    by_low = {w.lower(): w for w in menu}
    out: list[str] = []
    for name in systems:
        low = name.strip().lower()
        if low in synthetic:
            raise GenMediaError(f"{name!r} is one of SpinDoctor's Custom Wheels: its media comes from "
                                "the games' own wheels. Make it there, then rebuild the wheel.")
        hit = by_low.get(low)
        if hit is None:
            if not (config.databases_dir / name / f"{name}.xml").is_file():
                raise GenMediaError(f"No wheel named {name!r} on the Main Menu.")
            hit = name
        if hit not in out:
            out.append(hit)
    if not out:
        raise GenMediaError("Name a wheel with --system, or use --all.")
    return out


def name_matches(pattern: str, *names: str) -> bool:
    """Whether *pattern* (``*`` and ``?`` wildcards, any case) fits one of
    *names*.  Brackets count as written, too: "Rally [T+Eng]" is mostly a
    game's name, not a pattern for "Rally T"."""
    pattern = pattern.strip().lower()
    as_written = pattern.replace("[", "[[]")
    return any(fnmatch.fnmatchcase(name.lower(), p) for name in names for p in (pattern, as_written))


def matching(games: Iterable[GameState], patterns: Iterable[str]) -> list[GameState]:
    """The games whose name or title matches one of *patterns*
    (:func:`name_matches`); all of them without patterns."""
    wanted = [p for p in patterns if p.strip()]
    if not wanted:
        return list(games)
    return [g for g in games if any(name_matches(p, g.name, g.title) for p in wanted)]


def unmatched(names: Iterable[tuple[str, str]], patterns: Iterable[str]) -> list[str]:
    """The *patterns* that fit none of the ``(name, title)`` pairs: mistyped,
    or left over from another wheel."""
    names = list(names)
    return [p for p in patterns if p.strip() and not any(name_matches(p, *pair) for pair in names)]


# ─── disks, sides and tapes of one game ───────────────────────────────────────

#: Where a name starts naming one part of a game that comes on several:
#: "(Disk 2)", "(Side B)", "(Disk 1 Side B)", "(Disk 1sb)", "(Tape 2)", "(Disc 2)".
#: A number or a single letter follows the word, so "(Diskette)" isn't one.
_PART = re.compile(r"\s*\((?:dis[kc]|side|tape)\s*(?:\d|[a-z](?![a-z]))", re.I)
_PART_NUMBER = re.compile(r"\b(?:dis[kc]|tape)\s*(\d+|[a-z](?![a-z]))", re.I)
_PART_SIDE = re.compile(r"\bside\s*(\d+|[a-z](?![a-z]))|\d\s*s([a-z])(?![a-z])", re.I)


def part_base(name: str) -> str:
    """The whole game a disk, side or tape belongs to: *name* up to its first
    "(Disk", "(Side", "(Tape" or "(Disc" ("Realms of Darkness (USA) (Disk 2)
    (Adventure 2)" -> "Realms of Darkness (USA)"); "" for a name that names
    no part."""
    match = _PART.search(name)
    return name[:match.start()].strip() if match else ""


def part_rank(name: str) -> tuple[int, int]:
    """``(disk, side)`` of a part, by number or letter (A = 1); 1 for what
    the name doesn't say.  Disk 1 / Side A is ``(1, 1)``, "(Side B)" ``(1, 2)``,
    "(Disk 1sb)" ``(1, 2)``, "(Disk 2)" ``(2, 1)``."""
    def value(text: str) -> int:
        return int(text) if text.isdigit() else ord(text.lower()) - ord("a") + 1

    match = _PART.search(name)
    rest = name[match.start():] if match else ""
    disk = _PART_NUMBER.search(rest)
    side = _PART_SIDE.search(rest)
    return (value(disk.group(1)) if disk else 1,
            value(side.group(1) or side.group(2)) if side else 1)


def link_parts(games: Iterable[GameState]) -> dict[str, GameState]:
    """The later disks, sides and tapes of every game whose parts are on one
    wheel, by name, each with the first part (by :func:`part_rank`, so Disk 1
    / Side A) that has a video or still of its own.  HyperSpin shows a part's
    own media only, and a later part booted alone shows little of the game
    ("FILE NOT FOUND", a data disk's garbage), so its first part's video is
    the one to show.  Parts before that one, and every part of a game none of
    whose parts has media, aren't in it."""
    groups: dict[str, list[GameState]] = {}
    for game in games:
        base = part_base(game.name)
        if base:
            groups.setdefault(base.lower(), []).append(game)
    out: dict[str, GameState] = {}
    for group in groups.values():
        have = [g for g in group if g.video in ("yes", "still")]
        if not have or len(group) < 2:
            continue
        source = min(have, key=lambda g: (part_rank(g.name), len(g.name), g.name.lower()))
        for game in group:
            if game is not source and part_rank(game.name) >= part_rank(source.name):
                out[game.name] = source
    return out


def takes_part_video(game: GameState, source: Optional[GameState]) -> bool:
    """Whether copying *source*'s video (or still: :meth:`WheelState.from_part`)
    fills a gap of *game*: it shows no video of its own, or a still where
    *source* has a video."""
    if source is None or game.video in ("yes", "parent"):
        return False
    return game.video != "still" or source.video == "yes"


@dataclass
class PartCopy:
    """A later part that gets *source*'s video or still (*file*) copied."""
    game: GameState
    source: GameState
    file: Path

    @property
    def media(self) -> str:
        return "video" if self.file.suffix.lower() in _HS_VIDEO_EXTS else "still"


def media_file(state: WheelState, game: GameState,
               index: Optional[placeholders.PlaceholderIndex] = None) -> Optional[Path]:
    """*game*'s own video file, else its own still (not a placeholder), or None."""
    index = index or placeholders.PlaceholderIndex()
    found = _video_file(state, game, index)
    if found is not None:
        return found
    for ext in STILL_EXTS:
        path = state.video_dir / (game.stem + ext)
        try:
            if (path.is_file() and path.stat().st_size > 0 and not index.is_placeholder(path)
                    and mediafiles.check_file(path).counts):
                return path
        except OSError:
            continue
    return None


def make_part_copies(stage: Stage, copies: list[PartCopy], progress: Optional[Progress] = None) -> list[str]:
    """Stage each later part's copy of its first part's video or still, under
    its own name; returns what went wrong.  ``put-in`` then fills only places
    that are still empty, and ``undo`` takes them out, as for anything made."""
    errors: list[str] = []
    for n, copy in enumerate(copies, 1):
        game = copy.game
        if progress is not None:
            progress(n, len(copies), game.title)
        item = stage.new_item(game.system, game.name, game.title, copy.media, "copied", game.stem,
                              copy.file.suffix.lower(), f"{copy.source.name}'s {copy.media}")
        try:
            stage.add(item, source=copy.file)
        except OSError as exc:
            errors.append(f"{game.system} > {game.name}: {exc}")
    return errors


# ─── wheel pictures ───────────────────────────────────────────────────────────

@dataclass
class DrawJob:
    game: GameState
    source: Optional[Path] = None   # a picture already on the PC to copy; None = draw the title
    note: str = ""


def typical_size(folder: Path, default: tuple[int, int] = titleart.DEFAULT_SIZE) -> tuple[int, int]:
    """The usual size of the wheel pictures in *folder*, which HyperSpin shows
    at their natural size; *default* with fewer than five to go by."""
    from .fileinfo import _png_dimensions

    index = placeholders.PlaceholderIndex()
    widths, heights = [], []
    for paths in list(_files(folder, (".png",)).values())[:150]:
        if index.is_placeholder(paths[0]):
            continue
        try:
            w, h = _png_dimensions(paths[0])
        except (OSError, ValueError):
            continue
        widths.append(w)
        heights.append(h)
    if len(widths) < 5:
        return default
    w = sorted(widths)[len(widths) // 2]
    h = sorted(heights)[len(heights) // 2]
    return min(800, max(160, w)), min(400, max(60, h))


class LocalPictures:
    """Wheel pictures already on the PC that belong to a game under another
    file: its parent's, one saved under nearly the same name, or the same game
    on another wheel.

    The same game elsewhere needs the same database name, year and maker, so
    the NES and Genesis games of one title don't get each other's logo."""

    def __init__(self, config: Config, systems: Optional[Iterable[str]] = None):
        self.config = config
        self._systems = list(systems) if systems is not None else None
        self._art: dict[str, dict[str, list[Path]]] = {}
        self._index: dict[str, placeholders.PlaceholderIndex] = {}
        self._games: dict[str, dict] = {}
        self._spare: dict[str, dict[str, list[Path]]] = {}
        self._looked: dict[Path, bool] = {}

    def _shows(self, paths: Optional[list[Path]]) -> list[Path]:
        """*paths* without the files that hold no picture (:mod:`spindoctor.mediafiles`),
        each read once, and only when it would be used."""
        for p in paths or ():
            if p not in self._looked:
                self._looked[p] = mediafiles.check_file(p).counts
        return [p for p in paths or () if self._looked[p]]

    def _wheels(self) -> list[str]:
        if self._systems is None:
            try:
                self._systems = resolve_wheels(self.config, all_systems=True)
            except GenMediaError:
                self._systems = []
        return self._systems

    def _pictures(self, system: str) -> dict[str, list[Path]]:
        if system not in self._art:
            index = placeholders.PlaceholderIndex()
            found = _files(self.config.media_dir / system / "Images" / "Wheel", (".png",))
            self._art[system] = {stem: keep for stem, keep in
                                 ((s, [p for p in ps if not index.is_placeholder(p)])
                                  for s, ps in found.items()) if keep}
        return self._art[system]

    def _entries(self, system: str) -> dict:
        if system not in self._games:
            try:
                entries = load_database(system, self.config.databases_dir).games()
            except Exception:  # noqa: BLE001 - a broken database has no games to offer
                entries = {}
            self._games[system] = {name.lower(): e for name, e in entries.items()}
        return self._games[system]

    def _spares(self, system: str) -> dict[str, list[Path]]:
        """This wheel's pictures that belong to no game of it, by normalized name."""
        if system not in self._spare:
            known = {media_stem(n) for n in self._entries(system)}
            out: dict[str, list[Path]] = {}
            for stem, paths in self._pictures(system).items():
                if stem not in known:
                    out.setdefault(normalize(stem), []).extend(paths)
            self._spare[system] = out
        return self._spare[system]

    def find(self, game: GameState) -> tuple[Optional[Path], str]:
        """``(picture, where it's from)``, or ``(None, "")``."""
        own = self._pictures(game.system)
        if game.clone_of:
            hit = self._shows(own.get(media_stem(game.clone_of).lower()))
            if hit:
                return hit[0], f"its parent's, {game.clone_of}"
        spares = self._spares(game.system)
        for key in (normalize(game.name), normalize(game.title)):
            hit = self._shows(spares.get(key)) if key else []
            if len(hit) == 1:
                return hit[0], f"saved as {hit[0].name}"
        if game.year and game.manufacturer:
            low = game.stem.lower()
            for system in self._wheels():
                if system == game.system or low not in self._pictures(system):
                    continue
                e = self._entries(system).get(game.name.strip().lower())
                if (e is not None and (e.year or "").strip() == game.year
                        and (e.manufacturer or "").strip().lower() == game.manufacturer.lower()):
                    hit = self._shows(self._pictures(system)[low])
                    if hit:
                        return hit[0], f"from the {system} wheel"
        return None, ""


def plan_wheel_pictures(
    state: WheelState, *, games: Iterable[str] = (), show_hidden: bool = False, redraw: bool = False,
    local: Optional[LocalPictures] = None, overwrite: bool = False,
) -> tuple[list[DrawJob], int]:
    """``(jobs, left hidden)`` for one wheel.

    A game that isn't on the wheel because it has no picture would appear once
    it gets one, so it is left out unless *show_hidden*.  *redraw* makes drawn
    titles again (another style); real pictures are made again only with
    *overwrite*, which draws every game asked for."""
    jobs: list[DrawJob] = []
    kept_hidden = 0
    for game in matching(state.games, games):
        if not overwrite and (game.wheel == "yes" or (game.wheel == "drawn" and not redraw)):
            continue
        if game.hidden and not show_hidden:
            kept_hidden += 1
            continue
        source, note = local.find(game) if local is not None else (None, "")
        jobs.append(DrawJob(game, source, note))
    return jobs, kept_hidden


# ─── staging ──────────────────────────────────────────────────────────────────

@dataclass
class StageItem:
    system: str
    game: str
    title: str
    media: str          # "wheel", "video", "still" or "launch" (a launch screen layer)
    kind: str           # "drawn", "copied", "recorded", "clip", "picture" or "made"
    file: str           # below the staging folder, with / separators
    note: str = ""


class Stage:
    """One staged batch: ``stage.json``, the files as they'd lie in ``Media``,
    and ``review.html``."""

    def __init__(self, folder: Path, data: dict):
        self.folder = folder
        self.data = data
        self.items = [StageItem(**row) for row in data.get("items", [])]
        self._unsaved = 0

    @classmethod
    def create(cls, root: Path, what: str) -> "Stage":
        folder = unique_path(root / f"{datetime.now().strftime('%Y-%m-%d_%H%M%S')} {what}")
        folder.mkdir(parents=True)
        stage = cls(folder, {"what": what, "made": datetime.now().isoformat(timespec="seconds"),
                             "put_in": "", "items": []})
        stage.save()
        return stage

    @classmethod
    def load(cls, folder: Path) -> "Stage":
        try:
            return cls(folder, json.loads((folder / STAGE_FILE).read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError) as exc:
            raise GenMediaError(f"{folder} is not a staging folder: {exc}") from exc

    @property
    def name(self) -> str:
        return self.folder.name

    @property
    def put_in_at(self) -> str:
        return str(self.data.get("put_in") or "")

    @property
    def waiting_items(self) -> list[StageItem]:
        """The files still to put in: none once the batch is, and without
        those a put-in of only some wheels or games took."""
        if self.put_in_at:
            return []
        taken = {file for files in (self.data.get("put_in_files") or {}).values() for file in files}
        return [item for item in self.items if item.file not in taken]

    @property
    def left_out(self) -> set[str]:
        """The files a put-in left out because their place was filled.  While
        they wait, also again after an undo, ``put-in --all --overwrite``
        replaces nothing with them: what filled the place may be the real logo
        the drawn one stood in for."""
        return set(self.data.get("left_out") or ())

    def mark_put_in(self, manifest: str, items: Iterable[StageItem], left_out: Iterable[StageItem] = ()) -> None:
        """Remember that a put-in (its import *manifest*'s name) took *items*,
        and left those of *left_out* out because their place was filled.  A
        file deleted from the folder leaves the batch, unless it went in.  The
        batch is put in once none of its files waits."""
        files = {item.file for item in items}
        if files and len(files) < len(self.items):
            took = self._taken_by_manifest()
            for name in took:
                took[name] = [f for f in took[name] if f not in files]
            # Added to, as a record taken back within its second leaves its name free.
            took[manifest] = sorted(files.union(took.get(manifest, ())))
            self.data["put_in_files"] = took
        waiting = {item.file for item in self.waiting_items} - files
        gone = {file for file in waiting if not (self.folder / file).is_file()}
        self.items = [item for item in self.items if item.file not in gone]
        self.data["left_out"] = sorted(self.left_out.union(item.file for item in left_out) - gone)
        if self.items and waiting == gone and (files or not self.put_in_at):
            self.data["put_in"] = datetime.now().isoformat(timespec="seconds")
            self.data["put_in_manifest"] = manifest

    def mark_undone(self, manifest: str) -> None:
        """The put-in that wrote *manifest* was taken back: its files wait again."""
        self.data["put_in"] = ""
        self.data.pop("put_in_manifest", None)
        (self.data.get("put_in_files") or {}).pop(manifest, None)

    def _taken_by_manifest(self) -> dict[str, list[str]]:
        """``put_in_files``, with the files of a put-in that took the whole batch."""
        took = dict(self.data.get("put_in_files") or {})
        listed = {f for files in took.values() for f in files}
        rest = {i.file for i in self.items if i.file not in listed} if self.put_in_at else set()
        if rest:
            manifest = self.data.get("put_in_manifest") or ""
            took[manifest] = sorted(rest.union(took.get(manifest, ())))
        return took

    def _wait_again(self, file: str) -> None:
        """*file* is made (again) in a batch that may be put in already, as a
        carried-on recording does: it waits, and what went in before doesn't."""
        took = self._taken_by_manifest()
        if took:
            self.data["put_in_files"] = {name: [f for f in files if f != file] for name, files in took.items()}
        self.data["put_in"] = ""
        self.data.pop("put_in_manifest", None)
        if file in self.left_out:
            self.data["left_out"] = sorted(self.left_out - {file})

    def target(self, item: StageItem) -> Path:
        path = self.folder / item.file
        if not is_within(path, self.folder):
            raise GenMediaError(f"{item.file} is outside the staging folder")
        return path

    def new_item(self, system: str, game: str, title: str, media: str, kind: str, stem: str,
                 ext: str, note: str = "") -> StageItem:
        parts = ("Images", "Wheel") if media == "wheel" else ("Video",)
        rel = "/".join(("Media", system) + parts + (stem + ext,))
        return StageItem(system, game, title, media, kind, rel, note)

    def new_launch_item(self, system: str, game: str, title: str, folder: str, file_name: str,
                        note: str = "") -> StageItem:
        """A launch screen layer, staged as ``RocketLauncher/Fade/<system>/<folder>/<file_name>``:
        laid out like RocketLauncher's media folder, and as deep as the media
        files (:class:`_StagedTitles` finds the batch from it)."""
        rel = "/".join(("RocketLauncher", "Fade", system, folder, file_name))
        return StageItem(system, game, title, LAUNCH, LAUNCH_KIND, rel, note)

    def add(self, item: StageItem, *, data: Optional[bytes] = None, source: Optional[Path] = None) -> Path:
        """Write *item*'s file (unless it is there already) and remember it."""
        path = self.target(item)
        path.parent.mkdir(parents=True, exist_ok=True)
        if data is not None:
            atomic_write_bytes(path, data)
        elif source is not None:
            shutil.copy2(source, path)
        self._wait_again(item.file)
        self.items = [i for i in self.items if i.file != item.file] + [item]
        self._unsaved += 1
        if self._unsaved >= 50:  # a wheel can have thousands of games
            self.save()
        return path

    def save(self) -> None:
        self.data["items"] = [asdict(i) for i in self.items]
        checkpoint(self.folder / STAGE_FILE, self.data)
        self._unsaved = 0

    def finish(self) -> None:
        """Save, mark the stand-ins for anyone copying the files by hand, and
        write the review page."""
        self.save()
        marked: dict[Path, list[placeholders.Placeholder]] = {}
        for item in self.items:
            path = self.target(item)
            if item.kind in STANDIN_KINDS and item.system != FRONTEND and path.is_file():
                marked.setdefault(path.parent, []).append(placeholders.describe(path, item.kind, item.game))
        suffix = "".join(c for c in self.name.split(" ")[0] if c.isdigit())
        for folder, entries in marked.items():
            placeholders.record(folder, entries, f"{placeholders.LIST_PREFIX}-{suffix}.json")
        self.write_review()

    def write_review(self) -> Path:
        page = self.folder / REVIEW_FILE
        atomic_write_bytes(page, render_review(self).encode("utf-8"))
        return page


def stage_root(config: Config, custom: str = "") -> Path:
    """Where batches are staged: *custom*, else ``<output_dir>\\generated-media``,
    else ``~/.spindoctor/generated-media``."""
    if custom:
        return Path(custom)
    if config.output_dir:
        return Path(config.output_dir) / STAGE_DIR_NAME
    return CONFIG_DIR / STAGE_DIR_NAME


def list_stages(root: Path) -> list[Stage]:
    """Every staged batch, newest first."""
    if not root.is_dir():
        return []
    out = []
    for folder in sorted((d for d in root.iterdir() if (d / STAGE_FILE).is_file()), reverse=True):
        try:
            out.append(Stage.load(folder))
        except GenMediaError:
            continue
    return out


def find_stage(root: Path, name: str = "") -> Stage:
    """The batch called *name* (or at that path); the newest one that isn't
    put in yet without a name."""
    if name:
        for folder in (Path(name), root / name):
            if (folder / STAGE_FILE).is_file():
                return Stage.load(folder)
        raise GenMediaError(f"No staged batch named {name!r} in {root}.")
    for stage in waiting_stages(root):
        return stage
    raise GenMediaError(f"Nothing is waiting to be put in ({root}).")


def waiting_stages(root: Path) -> list[Stage]:
    """The staged batches with files still to put in, newest first."""
    return [stage for stage in list_stages(root) if stage.items and not stage.put_in_at]


def summarize_stage(stage: Stage) -> dict:
    """What a batch holds and whether it is in yet, for a list of them:
    ``name``, ``what``, ``made``, ``systems``, ``files``, how many are
    ``waiting``, and when it was ``put_in``."""
    return {
        "name": stage.name,
        "what": str(stage.data.get("what") or ""),
        "made": str(stage.data.get("made") or ""),
        "systems": list(dict.fromkeys(item.system for item in stage.items)),
        "files": len(stage.items),
        "waiting": len(stage.waiting_items),
        "put_in": stage.put_in_at,
    }


def delete_stage(stage: Stage) -> list[str]:
    """Delete a batch's folder, with everything in it.  Returns what went
    wrong.  A batch that couldn't all be deleted (a video open in a player)
    stays a batch, so it is still listed and can be deleted again."""
    from .backup import _remove

    last = stage.folder / STAGE_FILE
    errors: list[str] = []
    for entry in sorted(stage.folder.iterdir()):
        if entry == last:
            continue
        try:
            _remove(entry)
        except OSError as exc:
            errors.append(str(exc))
    if not errors:
        try:
            _remove(last)
            stage.folder.rmdir()
        except OSError as exc:
            errors.append(str(exc))
    return errors


_REVIEW_CSS = """
body{background:#1a1c22;color:#ddd;font:15px system-ui,Segoe UI,sans-serif;margin:24px}
h1{font-size:22px}h2{font-size:18px;margin-top:32px}
.grid{display:flex;flex-wrap:wrap;gap:14px}
.card{background:#262a33;border-radius:8px;padding:10px;width:320px}
.pic{background:repeating-conic-gradient(#3a3f4b 0 25%,#333843 0 50%) 0/20px 20px;border-radius:4px;
 display:flex;align-items:center;justify-content:center;min-height:120px}
img,video{max-width:100%;max-height:240px;display:block}
.name{font-weight:600;margin-top:8px;overflow-wrap:anywhere}.note{color:#9aa;font-size:13px}
.wide{width:480px}.screen{position:relative;width:100%;aspect-ratio:16/9;min-height:0}
.screen img{position:absolute;left:0;top:0;width:100%;height:100%;max-height:none}
"""


def render_review(stage: Stage) -> str:
    """A page of everything staged.  Local files only: no scripts, no links out."""
    from urllib.parse import quote

    said = {"drawn": "drawn title", "copied": "picture already on the PC", "recorded": "recorded from the game",
            "clip": "placeholder clip", "picture": "placeholder picture"}
    by_system: dict[str, list[StageItem]] = {}
    for item in stage.items:
        by_system.setdefault(item.system, []).append(item)
    parts = ["<!doctype html><meta charset=utf-8><title>", html.escape(stage.name), "</title><style>",
             _REVIEW_CSS, "</style><h1>", html.escape(stage.name), "</h1><p>", str(len(stage.items)),
             " file(s) made. Nothing is in HyperSpin yet: look through them, delete any file you "
             "don't want from this folder, then use <b>Put in</b>.</p>"]
    for system, items in by_system.items():
        parts += ["<h2>", html.escape(system), f" ({len(items)})</h2><div class=grid>"]
        screens: dict[str, list[StageItem]] = {}
        for item in items:
            if item.media == LAUNCH:
                folder = item.file.rsplit("/", 1)[0]
                if folder not in screens:
                    screens[folder] = []
                    parts.append(("launch", folder))     # placeholder, filled below
                screens[folder].append(item)
                continue
            src = html.escape(quote(item.file), quote=True)
            ext = os.path.splitext(item.file)[1].lower()
            if ext == ".mp4":
                media = f'<video controls preload=metadata src="{src}"></video>'
            elif ext == ".flv":
                media = "<span class=note>Flash video: open it from the folder</span>"
            else:
                media = f'<img loading=lazy src="{src}" alt="">'
            done = (f"{item.media} already on the PC" if item.kind == "copied" and item.media != "wheel"
                    else said.get(item.kind, item.kind))
            note = done + (f"; {item.note}" if item.note else "")
            parts += ["<div class=card><div class=pic>", media, "</div><div class=name>",
                      html.escape(item.title or item.game), "</div><div class=note>",
                      html.escape(f"{item.game} · {note}"), "</div></div>"]
        parts.append("</div>")
        parts = [_review_screen(screens[p[1]]) if isinstance(p, tuple) else p for p in parts]
    return "".join(parts)


def _review_screen(items: list[StageItem]) -> str:
    """One card for a launch screen: its Layer 1 with the other layers over
    it, as RocketLauncher shows them (without its own "Now loading" bar)."""
    from urllib.parse import quote

    items = sorted(items, key=lambda i: not i.file.rsplit("/", 1)[-1].lower().startswith(
        launchscreen.LAYER_1.lower() + "."))
    layers = "".join(f'<img loading=lazy src="{html.escape(quote(i.file), quote=True)}" alt="">' for i in items)
    first = items[0]
    notes = "; ".join(i.note for i in items if i.note)
    return ("<div class='card wide'><div class='pic screen'>" + layers + "</div><div class=name>"
            + html.escape(first.title or first.game) + "</div><div class=note>"
            + html.escape(f"{first.game} · launch screen" + (f"; {notes}" if notes else "")) + "</div></div>")


# ─── making pictures and placeholders ─────────────────────────────────────────

Progress = Callable[[int, int, str], None]


#: How ``make_wheel_pictures`` sizes the letters: "even" draws the titles of
#: one wheel at one letter size, "each" every title as large as it fits.
LETTER_SIZES = ("even", "each")


def kept_letter(state: WheelState, jobs: Iterable[DrawJob] = ()) -> tuple[Optional[float], int]:
    """``(letter size, titles)`` of the titles SpinDoctor drew for *state*'s
    wheel that stay on it, leaving out those *jobs* make again: the size most
    of them were drawn with (:func:`titleart.drawn_letter`), which the
    wheel's new titles get so they look alike, and how many stay.

    The size is None when no drawn title stays (the wheel's first titles, or
    a batch that draws them all again: it works out a size of its own, which
    its pictures then keep) or none says its size (drawn by a SpinDoctor
    that didn't keep it)."""
    again = {j.game.name for j in jobs if j.game.system.lower() == state.system.lower()}
    sizes: dict[float, int] = {}
    stay = 0
    for game in state.games:
        if game.wheel != "drawn" or game.name in again:
            continue
        stay += 1
        letter = titleart.drawn_letter(state.wheel_dir / (game.stem + ".png"))
        if letter is not None:
            sizes[letter] = sizes.get(letter, 0) + 1
    return (max(sizes, key=sizes.__getitem__) if sizes else None), stay


def make_wheel_pictures(stage: Stage, jobs: list[DrawJob], *, style: str = titleart.DEFAULT_STYLE,
                        size: Optional[tuple[int, int]] = None, font: Optional[Path] = None,
                        config: Optional[Config] = None, progress: Optional[Progress] = None,
                        colors=None, effect="style", glow_color=None, letters: str = "even",
                        kept: Optional[dict[str, float]] = None) -> list[str]:
    """Stage a picture for every job; returns what went wrong.

    *letters* "even" (the default) draws the titles of one wheel at one
    letter size (:func:`titleart.even_letter`), so a wheel's drawn titles
    look alike: on a real cabinet, "Goony" filled its picture while "House
    M.D. - Episode 1 - Globetrotting" had letters a third as tall. "each"
    draws every title as large as its picture allows.

    *kept*: by wheel, the letter size of its titles drawn before
    (:func:`kept_letter`).  That wheel's titles get it instead of a size
    worked out from this batch, so games added to a wheel later look like
    the rest without drawing them all again.  A title too long for it is
    drawn as large as it fits, like the longest titles of any batch."""
    if letters not in LETTER_SIZES:
        raise ValueError(f"letters must be one of {LETTER_SIZES}, not {letters!r}")
    sizes: dict[str, tuple[int, int]] = {}
    even: dict[str, Optional[float]] = {}
    errors: list[str] = []

    def size_of(system: str) -> tuple[int, int]:
        if size is not None:
            return size
        if system not in sizes:
            sizes[system] = (typical_size(config.media_dir / system / "Images" / "Wheel")
                             if config is not None else titleart.DEFAULT_SIZE)
        return sizes[system]

    for n, job in enumerate(jobs, 1):
        game = job.game
        if progress is not None:
            progress(n, len(jobs), game.title)
        kind = "copied" if job.source else "drawn"
        item = stage.new_item(game.system, game.name, game.title, "wheel", kind, game.stem, ".png", job.note)
        try:
            if job.source:
                stage.add(item, source=job.source)
                continue
            if letters == "even" and game.system not in even and kept and game.system in kept:
                even[game.system] = kept[game.system]
            elif letters == "even" and game.system not in even:
                titles = [j.game.title for j in jobs if not j.source and j.game.system == game.system]
                try:
                    even[game.system] = titleart.even_letter(titles, size_of(game.system), font, style, effect)
                except titleart.TitleArtError:
                    even[game.system] = None    # a title can't be laid out: each is drawn on its own
            stage.add(item, data=titleart.draw_title(game.title, style, size_of(game.system), font,
                                                     colors=colors, effect=effect, glow_color=glow_color,
                                                     letter=even.get(game.system)))
        except (OSError, titleart.TitleArtError) as exc:
            errors.append(f"{game.system} > {game.name}: {exc}")
    return errors


def plan_placeholders(state: WheelState, *, games: Iterable[str] = (), show_hidden: bool = False,
                      redo: bool = False) -> list[GameState]:
    """The games of one wheel that have neither a video nor a still.  Games
    HyperSpin hides get none unless *show_hidden*: nobody would see it."""
    if state.problem or state.video_problem:
        return []
    return [g for g in matching(state.games, games)
            if (g.video in ("no", "broken") or (redo and g.video == "placeholder")) and (show_hidden or not g.hidden)]


def make_placeholders(stage: Stage, games: list[GameState], *, kind: str = "clip",
                      background: str = "blue", text: str = "", tools=None,
                      progress: Optional[Progress] = None) -> list[str]:
    """Stage a "No video found" clip (or a "No screenshot found" picture) with
    the title of every game; returns what went wrong."""
    from .clips import ClipError

    message = text or (NO_VIDEO_TEXT if kind == "clip" else NO_SCREENSHOT_TEXT)
    errors: list[str] = []
    for n, game in enumerate(games, 1):
        if progress is not None:
            progress(n, len(games), game.title)
        try:
            card = titleart.draw_card(message, game.title, background)
            if kind == "picture":
                stage.add(stage.new_item(game.system, game.name, game.title, "still", kind, game.stem,
                                         ".png"), data=card)
                continue
            item = stage.new_item(game.system, game.name, game.title, "video", kind, game.stem, ".mp4")
            _card_video(stage, item, card, tools.make_card_clip)
        except (OSError, titleart.TitleArtError, ClipError) as exc:
            errors.append(f"{game.system} > {game.name}: {exc}")
    return errors


def no_video_clip(config: Config) -> Path:
    """HyperSpin's own clip for games without a video (:func:`make_frontend_clip`)."""
    return config.media_dir / FRONTEND / "Video" / NO_VIDEO_FILE


def make_frontend_clip(stage: Stage, *, background: str = "blue", text: str = "", tools=None) -> StageItem:
    """Stage a new clip for HyperSpin's own ``No Video.flv``, which it plays
    for every game on every wheel that has no video."""
    stem, ext = os.path.splitext(NO_VIDEO_FILE)
    item = stage.new_item(FRONTEND, stem, NO_VIDEO_TEXT, "video", "clip", stem, ext,
                          "plays for every game without a video")
    _card_video(stage, item, titleart.draw_card(text or NO_VIDEO_TEXT, "", background), tools.make_card_flv)
    return item


def _card_video(stage: Stage, item: StageItem, card: bytes, make) -> None:
    out = stage.target(item)
    png = stage.folder / "card.png"
    atomic_write_bytes(png, card)
    try:
        make(png, out)
        stage.add(item)
    finally:
        try:
            png.unlink()
        except OSError:
            pass


# ─── a wheel's Main Menu video ───────────────────────────────────────────────

MAIN_MENU = "Main Menu"
MENU_CLIPS = 8
#: A Main Menu video made from one clip takes this many parts' length of it,
#: so a one-game wheel's video isn't a few seconds on a loop.
ONE_CLIP_PARTS = 3


@dataclass
class MenuVideoJob:
    """The clips a wheel's Main Menu video is made from, or why it isn't made."""
    system: str
    clips: list[Path] = field(default_factory=list)
    titles: list[str] = field(default_factory=list)
    why: str = ""


def _video_file(state: WheelState, game: GameState, index: placeholders.PlaceholderIndex) -> Optional[Path]:
    """*game*'s own video file (not a placeholder, nor a file that holds no
    video), or None."""
    for ext in _HS_VIDEO_EXTS:
        path = state.video_dir / (game.stem + ext)
        try:
            if (path.is_file() and path.stat().st_size > 0 and not index.is_placeholder(path)
                    and mediafiles.check_file(path).counts):
                return path
        except OSError:
            continue
    return None


def plan_menu_video(menu: WheelState, state: WheelState, games: Iterable[str] = (),
                    count: int = MENU_CLIPS, overwrite: bool = False) -> MenuVideoJob:
    """Which of *state*'s own videos make its Main Menu video: the games named
    (name or title, ``*`` and ``?``) in the order given, else *count* spread
    evenly over the wheel.  Stills, placeholders and parents' videos don't
    count.  Nothing when the Main Menu (*menu*) has a video for the wheel
    already, or none of its games has a video.  One clip is enough: a wheel
    with one game (or one video) gets a longer part of it
    (:func:`make_menu_video`)."""
    job = MenuVideoJob(state.system)
    entry = next((g for g in menu.games if g.name.lower() == state.system.lower()), None)
    if entry is None:
        job.why = "it isn't on the Main Menu"
    elif entry.video in ("yes", "still") and not overwrite:
        job.why = "the Main Menu has a video for it already"
    elif menu.video_problem or state.problem or state.video_problem:
        job.why = menu.video_problem or state.problem or state.video_problem
    if job.why:
        return job
    index = placeholders.PlaceholderIndex()
    have = [(g, p) for g in state.games if g.video == "yes" for p in [_video_file(state, g, index)] if p]
    wanted = [w for w in games if w.strip()]
    if wanted:
        picked = []
        for pattern in wanted:
            picked += [(g, p) for g, p in have if (g, p) not in picked and name_matches(pattern, g.name, g.title)]
    elif len(have) <= count:
        picked = have
    else:
        step = len(have) / count        # more than 1, so no clip comes twice
        picked = [have[int(i * step)] for i in range(count)]
    if not picked:
        job.why = "none of its games have a video"
        return job
    job.clips = [p for _g, p in picked]
    job.titles = [g.title for g, _p in picked]
    return job


def make_menu_video(stage: Stage, job: MenuVideoJob, *, tools, seconds: float = clips.MONTAGE_PIECE,
                    start: float = clips.MONTAGE_FROM, size: tuple[int, int] = clips.CLIP_SIZE) -> StageItem:
    """Stage ``Media\\Main Menu\\Video\\<wheel>.mp4``, *seconds* of each clip of
    *job* from *start* seconds in, one after another, at *size*
    (:meth:`clips.Tools.make_montage`). A job of one clip takes
    :data:`ONE_CLIP_PARTS` times as long of it (as much as the clip has)."""
    one = len(job.clips) == 1
    item = stage.new_item(MAIN_MENU, job.system, job.system, "video", "montage", media_stem(job.system), ".mp4",
                          f"{len(job.clips)} clip{'' if one else 's'}: " + ", ".join(job.titles))
    tools.make_montage(job.clips, stage.target(item), seconds=seconds * ONE_CLIP_PARTS if one else seconds,
                       start=start, size=tuple(size))
    stage.add(item)
    return item


# ─── launch screens ───────────────────────────────────────────────────────────

@dataclass
class LaunchJob:
    """One RocketLauncher launch screen to make (:mod:`spindoctor.launchscreen`):
    a game's, or the wheel's own when *game* is None."""
    system: str
    folder: str                         # its folder under Fade\<system>: the game's name, or _Default
    game: Optional[GameState] = None
    source: launchscreen.Source = field(default_factory=launchscreen.Source)
    logo: Optional[Path] = None         # the game's wheel picture, or the wheel's Main Menu logo
    art: list[Path] = field(default_factory=list)

    @property
    def name(self) -> str:
        return self.game.name if self.game is not None else launchscreen.WHEEL_SCREEN

    @property
    def title(self) -> str:
        return self.game.title if self.game is not None else f"{self.system} (the wheel's own screen)"


@dataclass
class LaunchPlan:
    """The launch screens one wheel gets, and the games left out."""
    jobs: list[LaunchJob] = field(default_factory=list)
    have: int = 0               # games with a launch screen of their own
    from_parent: int = 0        # clones without one, which show their parent's
    hidden: int = 0             # games the wheel hides, which can't be started from it
    wheel_has: bool = False     # the wheel has a screen of its own


@dataclass
class _WheelPictures:
    """A wheel's pictures and videos a launch screen can come from, each
    folder listed once (:func:`_files`, by lower-case name)."""
    backgrounds: dict[str, Path]
    stills: dict[str, list[Path]]
    videos: dict[str, list[Path]]
    index: placeholders.PlaceholderIndex = field(default_factory=placeholders.PlaceholderIndex)

    def own(self, paths: list[Path], exts: tuple[str, ...], known: bool) -> Optional[Path]:
        """The first of *paths* (in *exts*' order) that isn't a placeholder
        and holds a picture or video.  When :func:`wheel_state` found one
        among them (*known*) and there is only one, that is it, unread."""
        paths = sorted(paths, key=lambda p: exts.index(p.suffix.lower()) if p.suffix.lower() in exts else len(exts))
        if known and len(paths) == 1:
            return paths[0]
        for path in paths:
            if not self.index.is_placeholder(path) and mediafiles.check_file(path).counts:
                return path
        return None


def launch_source(state: WheelState, game: GameState, pictures: launchscreen.Pictures,
                  found: _WheelPictures) -> launchscreen.Source:
    """Where *game*'s background comes from: your picture (``--picture``),
    else its own background picture (``Images\\Backgrounds``), else its still
    in the video folder, else a frame of its video (not a placeholder, nor a
    parent's), else none."""
    yours = pictures.find(game.stem, game.name, game.title)
    if yours is not None:
        return launchscreen.Source("yours", yours, f"from your picture {yours.name}")
    low = game.stem.lower()
    picture = found.backgrounds.get(low)
    if picture is not None and mediafiles.check_file(picture).counts:
        return launchscreen.Source("background", picture, f"from its background picture {picture.name}")
    if state.video_problem or game.video not in ("yes", "still"):     # neither its own video nor still is there
        return launchscreen.Source()
    still = found.own(found.stills.get(low, []), STILL_EXTS, game.video == "still")
    if still is not None:
        return launchscreen.Source("still", still, f"from its still {still.name}")
    video = found.own(found.videos.get(low, []), _HS_VIDEO_EXTS, game.video == "yes")
    if video is not None:
        return launchscreen.Source("video", video, f"from its video {video.name}")
    return launchscreen.Source()


def plan_launch_screens(state: WheelState, fade: launchscreen.FadeSettings, *, games: Iterable[str] = (),
                        overwrite: bool = False, wheel_screen: bool = True,
                        pictures: Optional[launchscreen.Pictures] = None,
                        art: Iterable[str] = launchscreen.DEFAULT_ART, logo: bool = True) -> LaunchPlan:
    """The launch screens *state*'s wheel gets.

    A game gets one when its folder under ``Fade\\<System>`` has no Layer 1
    picture (any, with *overwrite*), it isn't hidden, and it isn't a clone
    that shows its parent's: RocketLauncher takes a clone's layers from its
    parent's folder, when its own has none.  The wheel's own screen
    (``_Default``) is planned with *wheel_screen* when no games are named and
    the wheel has none (in ``_Default\\Horizontal``, which comes first, or
    ``_Default``).  *art* names the theme slots whose pictures go bottom left,
    and *logo* whether the game's wheel picture goes at the top."""
    plan = LaunchPlan()
    if state.problem:
        return plan
    games = list(games)
    pictures = pictures or launchscreen.Pictures()
    folders = launchscreen.FadeFolders(fade, state.system)
    images = state.wheel_dir.parent
    no_videos = bool(state.video_problem)
    found = _WheelPictures(launchscreen.picture_index(images / "Backgrounds"),
                           {} if no_videos else _files(state.video_dir, STILL_EXTS),
                           {} if no_videos else _files(state.video_dir, _HS_VIDEO_EXTS))
    slots = [(slot, launchscreen.picture_index(images / slot)) for slot in art]
    wheel_art = _files(state.wheel_dir, (".png",))
    picked = matching(state.games, games)

    def own(name: str) -> bool:
        return bool(folders.layers(media_stem(name)))

    making: dict[str, GameState] = {}
    for game in picked:
        if game.hidden:
            plan.hidden += 1
        elif own(game.name) and not overwrite:
            plan.have += 1
        else:
            making[game.name.lower()] = game
    for game in list(making.values()):
        parent = game.clone_of
        if parent and not own(game.name) and (own(parent) or parent.lower() in making):
            plan.from_parent += 1
            continue
        logo_file = None
        if logo and game.wheel in ("yes", "drawn"):
            logo_file = next(iter(wheel_art.get(game.stem.lower(), [])), None)
        plan.jobs.append(LaunchJob(
            state.system, media_stem(game.name), game, launch_source(state, game, pictures, found),
            logo_file, [found[game.stem.lower()] for _slot, found in slots if game.stem.lower() in found]))
    if wheel_screen and not games:
        if folders.wheel_screen() and not overwrite:
            plan.wheel_has = True
        else:
            yours = pictures.find(state.system, launchscreen.WHEEL_SCREEN)
            source = (launchscreen.Source("yours", yours, f"from your picture {yours.name}") if yours
                      else launchscreen.Source(note="plain background"))
            menu_logo = images.parent.parent / MAIN_MENU / "Images" / "Wheel" / f"{media_stem(state.system)}.png"
            plan.jobs.append(LaunchJob(state.system, launchscreen.WHEEL_SCREEN, None, source,
                                       menu_logo if logo and menu_logo.is_file() else None))
    return plan


def make_launch_screens(stage: Stage, jobs: list[LaunchJob], settings: dict[str, launchscreen.FadeSettings], *,
                        tools=None, frame_at: Optional[float] = None,
                        progress: Optional[Progress] = None) -> list[str]:
    """Stage each job's Layer 1 (``Layer 1.jpg``) and Layer 2 (named with
    the wheel's ``Fade_Layer_2_Prefix``, from *settings*), at the wheel's fade
    base resolution; returns what went wrong.  A game's background from its
    video needs *tools* (:func:`clips.find_tools`): the frame *frame_at*
    seconds in, else the liveliest of a few."""
    errors: list[str] = []
    for n, job in enumerate(jobs, 1):
        if progress is not None:
            progress(n, len(jobs), job.title)
        fade = settings[job.system]
        dims = tuple(fade.size)
        try:
            note = job.source.note
            if job.source.kind == "video":
                if tools is None:
                    raise clips.ClipError("its background comes from its video, which needs ffmpeg")
                frame, at = launchscreen.video_frame(tools, job.source.path, stage.folder, frame_at)
                layer1 = launchscreen.background(frame, dims)
                note += f", {at:g} s in"
            elif job.source.path is not None:
                layer1 = launchscreen.background(launchscreen.open_picture(job.source.path), dims)
            else:
                layer1 = launchscreen.plain_background(dims)
            shows = (["its Main Menu logo" if job.game is None else "its wheel picture"] if job.logo else []) + [
                p.parent.name for p in job.art]
            layer2 = launchscreen.foreground(
                dims, launchscreen.open_picture(job.logo) if job.logo else None,
                [launchscreen.open_picture(p) for p in job.art], wheel=job.game is None)
            data1, data2 = launchscreen.jpeg(layer1), launchscreen.png(layer2)
        except (OSError, ValueError, RuntimeError) as exc:     # ClipError and TitleArtError are RuntimeErrors
            errors.append(f"{job.system} > {job.name}: {exc}")
            continue
        stage.add(stage.new_launch_item(job.system, job.name, job.title, job.folder,
                                        launchscreen.LAYER_1 + ".jpg", note), data=data1)
        stage.add(stage.new_launch_item(job.system, job.name, job.title, job.folder, fade.layer2 + ".png",
                                        ", ".join(shows) if shows else "nothing over the background"),
                  data=data2)
    return errors


# ─── putting it in ────────────────────────────────────────────────────────────

@dataclass
class PutIn:
    item: StageItem
    source: Path
    target: Path
    action: str         # "new", "replace" (a stand-in, or the Frontend clip) or "skip"
    why: str = ""
    #: A video for a game that has a still in the video place: that still
    #: (:attr:`GameState.stills`).  With "replace" (--overwrite) it goes once
    #: the video is in, kept for undo; with "new" it stays beside the video.
    stills: list[Path] = field(default_factory=list)
    #: With "replace": what goes may be the user's own (not a stand-in, nor a
    #: file with no picture or video in it).
    own: bool = False
    #: With "skip": the staged file, of a better batch, that goes in this one's place.
    better: Optional[Path] = None
    #: With "skip": its place is filled (see :attr:`Stage.left_out`).
    filled: bool = False


def replaced_media(plan: Iterable[PutIn]) -> list[Path]:
    """The files that may be the user's own which *plan* replaces (kept for undo)."""
    return [path for p in plan if p.action == "replace" and p.own for path in p.stills or [p.target]]


def plan_put_in(config: Config, stage: Stage, *, systems: Iterable[str] = (),
                games: Iterable[str] = (), overwrite: bool = False, waiting: bool = False,
                named: bool = True, states: Optional[dict[str, WheelState]] = None) -> list[PutIn]:
    """What each staged file would do now.  A place filled since it was made
    is skipped.  With *waiting*, only the files no put-in took yet: one that
    is in may have been taken out again on purpose.  Not *named*, the user
    didn't pick this batch: *overwrite* doesn't count for what an earlier
    put-in left out (:attr:`Stage.left_out`).  *states* keeps the wheels
    looked at, for the next batch's plan."""
    wanted = {s.strip().lower() for s in systems}
    patterns = [p for p in games if p.strip()]
    states = {} if states is None else states
    passed_over = stage.left_out if overwrite and not named else set()
    by_name: dict[str, dict[str, GameState]] = {}
    fades: dict[str, Optional[launchscreen.FadeSettings]] = {}
    out: list[PutIn] = []
    for item in stage.waiting_items if waiting else stage.items:
        if wanted and item.system.lower() not in wanted:
            continue
        if patterns and not any(name_matches(p, item.game, item.title) for p in patterns):
            continue
        source = stage.target(item)
        if not source.is_file():
            out.append(PutIn(item, source, Path(), "skip", _REMOVED))
            continue
        if item.system == FRONTEND:
            target = no_video_clip(config)
            out.append(PutIn(item, source, target, "replace" if target.exists() else "new",
                             "the old clip is kept for undo" if target.exists() else "", own=target.exists()))
            continue
        replaces = overwrite and item.file not in passed_over
        if item.system not in by_name:
            if item.system not in states:
                states[item.system] = wheel_state(config, item.system)
            by_name[item.system] = {g.name: g for g in states[item.system].games}
        if item.media == LAUNCH:
            if item.system not in fades:
                fades[item.system] = launch_fade(config, item.system)
            out.append(_place_launch(fades[item.system], states[item.system],
                                     by_name[item.system].get(item.game), item, source, replaces))
        else:
            out.append(_place(states[item.system], by_name[item.system].get(item.game), item, source, replaces))
        if overwrite and not replaces and out[-1].filled:
            out[-1].why = "its place was filled before: put in this batch by itself to replace what is there"
    _whole_screens(out)
    return out


_REMOVED = "removed from the staging folder"


def _whole_screens(plan: list[PutIn]) -> None:
    """A launch screen goes in whole: when one of a game's layers is left
    out (its own Layer 1 stays, say), so are the others, or the batch's
    Layer 2 would go over the game's own background.  A layer deleted from
    the staging folder doesn't hold the others back."""
    screens: dict[tuple[str, str], list[PutIn]] = {}
    for p in plan:
        if p.item.media == LAUNCH:
            screens.setdefault((p.item.system.lower(), p.item.file.rsplit("/", 1)[0].lower()), []).append(p)
    for layers in screens.values():
        held = next((p for p in layers if p.action == "skip" and p.why != _REMOVED), None)
        for p in layers if held is not None else ():
            if p.action != "skip":
                p.action, p.why = "skip", f"its screen goes in whole, and {Path(held.item.file).name} can't: {held.why}"
                p.filled = held.filled


def launch_fade(config: Config, system: str) -> Optional[launchscreen.FadeSettings]:
    """*system*'s :class:`~spindoctor.launchscreen.FadeSettings`, or None
    without a RocketLauncher folder."""
    rl_dir = Path(config.rocketlauncher_dir) if config.rocketlauncher_dir else None
    if rl_dir is None or not rl_dir.is_dir():
        return None
    return launchscreen.fade_settings(rl_dir, system)


def _place_launch(fade: Optional[launchscreen.FadeSettings], state: WheelState, game: Optional[GameState],
                  item: StageItem, source: Path, overwrite: bool = False) -> PutIn:
    """Where a launch screen layer goes in RocketLauncher's ``Media\\Fade``,
    and whether it may: only where RocketLauncher finds no picture of that
    layer yet; with *overwrite*, also over the one picture of the same name
    (kept for undo).  Another name or several pictures there would leave
    RocketLauncher picking one at random, so those must go by hand."""
    folder = item.file.split("/")[-2]

    def skip(why: str, filled: bool = False) -> PutIn:
        return PutIn(item, source, target, "skip", why, filled=filled)

    if fade is None:
        target = Path()
        return skip("rocketlauncher_dir isn't set or doesn't exist (spindoctor config set rocketlauncher_dir ...)")
    target = fade.folder(item.system, folder) / source.name
    layer = source.stem
    if layer.lower() not in (launchscreen.LAYER_1.lower(), fade.layer2.lower()):
        return skip(f"RocketLauncher looks for Layer 2 as {fade.layer2}* now (Fade_Layer_2_Prefix), "
                    f"not {layer}: make it again")
    if item.game == launchscreen.WHEEL_SCREEN:
        first = launchscreen.layer_files(fade.folder(item.system, folder) / "Horizontal", layer)
        if first:
            return skip(f"RocketLauncher shows {first[0].name} in {folder}\\Horizontal first")
    elif state.problem:
        return skip(state.problem)
    elif game is None:
        return skip("the game isn't on the wheel any more")
    there = launchscreen.layer_files(target.parent, layer)
    if not there:
        return PutIn(item, source, target, "new")
    names = ", ".join(p.name for p in there)
    if overwrite and len(there) == 1 and there[0].name.lower() == target.name.lower():
        return PutIn(item, source, target, "replace", f"replaces its {there[0].name} (kept for undo)", own=True)
    if overwrite:
        return skip(f"it has {names}, another name or more than one: RocketLauncher would pick one at "
                    "random, so replace it by hand", filled=True)
    return skip(f"it has a {layer} picture of its own ({names})", filled=True)


# Placeholders stand in for nothing; they never replace media, even with --overwrite.
PLACEHOLDER_KINDS = ("clip", "picture")


def _place(state: WheelState, game: Optional[GameState], item: StageItem, source: Path,
           overwrite: bool = False) -> PutIn:
    def skip(why: str, filled: bool = False) -> PutIn:
        return PutIn(item, source, target, "skip", why, filled=filled)

    target = (state.wheel_dir if item.media == "wheel" else state.video_dir) / source.name
    if state.problem:
        return skip(state.problem)
    if game is None:
        return skip("the game isn't on the wheel any more")
    standin = item.kind in STANDIN_KINDS
    replace_real = overwrite and item.kind not in PLACEHOLDER_KINDS

    def over_broken(slot: str) -> PutIn:
        """Where the place holds a file with no picture or video in it
        (``game.broken``): that file is replaced, kept for undo, when it has
        the staged file's name; a video goes in beside such a still, as
        HyperSpin plays a video before a still; else it must go first."""
        name, holds = game.broken[slot]
        sort = "video" if os.path.splitext(name)[1].lower() in _HS_VIDEO_EXTS else "picture"
        if name.lower() == target.name.lower():
            return PutIn(item, source, target, "replace",
                         f"replaces {name}, which holds no {sort} ({holds}; kept for undo)")
        if slot == "video" and item.media == "video" and sort == "picture":
            return PutIn(item, source, target, "new", f"plays instead of {name}, which holds no picture ({holds})")
        return skip(f"{name} there holds no {sort} ({holds}) and would still be shown: "
                    f"move it out of {target.parent}, then put this in")

    if item.media == "wheel":
        if game.wheel == "broken":
            return over_broken("wheel")
        if game.wheel == "yes":
            if replace_real and target.is_file():
                return PutIn(item, source, target, "replace", "replaces its wheel picture (kept for undo)", own=True)
            return skip("it has a wheel picture now" if not replace_real
                        else "its wheel picture has another name or type; replace it by hand", filled=True)
        if game.wheel == "drawn" and standin and _newer_there(source, target):
            return skip("a newer drawn picture is there", filled=True)
        return PutIn(item, source, target, "replace" if game.wheel == "drawn" else "new")
    if state.video_problem:
        return skip(state.video_problem)
    if game.video == "broken":
        return over_broken("video")
    if game.video == "yes" or (game.video == "still" and item.media == "still"):
        if replace_real and target.is_file():
            return PutIn(item, source, target, "replace", "replaces its video (kept for undo)", own=True)
        if replace_real:
            return skip("its video has another name or type; replace it by hand", filled=True)
        return skip("it has a video now" if game.video == "yes" else "it has a still picture now", filled=True)
    if standin and game.video in ("still", "parent"):
        return skip("it has a still picture now" if game.video == "still" else "it plays its parent's video",
                    filled=True)
    if game.video == "still" and item.media == "video" and game.stills:
        # A video for a game that has a still: two files in one place.  With
        # --overwrite the video replaces the still, as it would real media
        # under its own name; without, the still stays, and the plan says so.
        stills = [state.video_dir / name for name in game.stills]
        names = " and ".join(game.stills)
        one = len(stills) == 1
        if replace_real:
            return PutIn(item, source, target, "replace",
                         f"replaces its {'still' if one else 'stills'} {names} (kept for undo)", stills, own=True)
        return PutIn(item, source, target, "new",
                     f"its {'still' if one else 'stills'} {names} {'stays' if one else 'stay'} beside it "
                     f"(--overwrite replaces {'it' if one else 'them'})", stills)
    if game.video == "placeholder" and standin and _newer_there(source, target):
        return skip("a newer placeholder is there", filled=True)
    return PutIn(item, source, target, "replace" if game.video == "placeholder" else "new")


def _newer_there(source: Path, target: Path) -> bool:
    """Whether the stand-in at *target* was made after the staged *source*:
    an older batch put in later must not replace it.  Staged files keep the
    time they were made, and put-in's copies keep it too."""
    try:
        return target.stat().st_mtime > source.stat().st_mtime
    except OSError:
        return False


def _slot(item: StageItem) -> tuple[str, str, str]:
    """The place a staged file fills: the wheel picture, the video (a still
    plays in the video's place), or one layer of a launch screen."""
    if item.media == LAUNCH:
        return item.system.lower(), item.game.lower(), "launch:" + item.file.rsplit("/", 1)[-1].lower()
    return item.system.lower(), item.game.lower(), "wheel" if item.media == "wheel" else "video"


def _better(item: StageItem, stage: Stage) -> tuple:
    """How good a file is for its place: real media over a stand-in, a video
    over a still, then the newest batch."""
    return (item.kind not in STANDIN_KINDS, item.media == "video",
            str(stage.data.get("made") or ""), stage.name)


def waiting_files(root: Path) -> dict[tuple[str, str, str], str]:
    """For every place a staged file not put in yet would fill (``(system,
    game, "wheel" or "video")``, lower case), the newest such batch's name."""
    out: dict[tuple[str, str, str], str] = {}
    for stage in list_stages(root):     # newest first
        for item in stage.waiting_items:
            out.setdefault(_slot(item), stage.name)
    return out


def plan_put_in_all(config: Config, stages: Iterable[Stage], *, systems: Iterable[str] = (),
                    games: Iterable[str] = (), overwrite: bool = False) -> list[tuple[Stage, list[PutIn]]]:
    """Each batch's plan, with every place given the best of all the batches'
    files for it (see :func:`_better`); the others are left out, naming the
    batch whose file goes in.  So the order batches were made or put in no
    longer matters.  HyperSpin's own No Video clip goes in by itself, and so
    does, with *overwrite*, what was left out of its batch before."""
    systems, games = list(systems), list(games)
    plans = []
    states: dict[str, WheelState] = {}
    for stage in stages:
        plans.append((stage, plan_put_in(config, stage, systems=systems, games=games, overwrite=overwrite,
                                         waiting=True, named=False, states=states)))
    best: dict[tuple[str, str, str], tuple[tuple, PutIn, Stage]] = {}
    for stage, plan in plans:
        for p in plan:
            if p.item.system == FRONTEND and p.action != "skip":
                p.action, p.why = "skip", "HyperSpin's own No Video clip is put in by itself"
            if p.action == "skip":
                continue
            rank = _better(p.item, stage)
            if _slot(p.item) not in best or rank > best[_slot(p.item)][0]:
                best[_slot(p.item)] = (rank, p, stage)
    for _stage, plan in plans:
        for p in plan:
            if p.action != "skip" and best[_slot(p.item)][1] is not p:
                _rank, winner, batch = best[_slot(p.item)]
                p.action, p.why, p.better = "skip", f"the one from {batch.name} goes in", winner.source
    return plans


def next_put_in(config: Config, root: Path, *, systems: Iterable[str] = (), games: Iterable[str] = (),
                overwrite: bool = False) -> tuple[Stage, list[PutIn]]:
    """The batch ``put-in`` takes without a name, with its plan: the newest
    that has something to put in now, else the newest waiting."""
    systems, games = list(systems), list(games)
    states: dict[str, WheelState] = {}
    newest: Optional[tuple[Stage, list[PutIn]]] = None
    for stage in waiting_stages(root):
        plan = plan_put_in(config, stage, systems=systems, games=games, overwrite=overwrite,
                           waiting=not games, named=False, states=states)
        if any(p.action != "skip" for p in plan):
            return stage, plan
        newest = newest or (stage, plan)
    if newest is None:
        raise GenMediaError(f"Nothing is waiting to be put in ({root}).")
    return newest


def replaced_by_put_in(config: Config, root: Path, batch: str = "", overwrite: bool = True,
                       games: Iterable[str] = ()) -> dict[str, list[Path]]:
    """What ``put-in BATCH`` (``--all`` without a *batch*), with ``--game``
    for *games*, would replace (:func:`replaced_media`), by batch name, to ask
    about first.  Without *overwrite* that is at most HyperSpin's own No Video clip."""
    games = list(games)
    if batch:
        stage = find_stage(root, batch)
        plans = [(stage, plan_put_in(config, stage, systems=() if overwrite else (FRONTEND,), games=games,
                                     overwrite=overwrite, waiting=bool(stage.waiting_items) and not games))]
    else:
        plans = plan_put_in_all(config, waiting_stages(root), games=games, overwrite=overwrite)
    found = {stage.name: replaced_media(plan) for stage, plan in plans}
    return {name: paths for name, paths in found.items() if paths}


def put_in(config: Config, stage: Stage, plan: list[PutIn], manifest_dir: Optional[Path] = None,
           overwrite: bool = False):
    """Copy the planned files into HyperSpin's media.  Returns ``media-scan``'s
    :class:`~spindoctor.media_scan.ImportResult`; ``media-scan --undo`` (or
    :func:`undo_put_in`) takes the files out again and puts replaced ones back."""
    return put_in_many(config, [(stage, plan)], manifest_dir=manifest_dir,
                       source_dir=stage.folder, label=f"generate-media: {stage.name}", overwrite=overwrite)


def put_in_many(config: Config, plans: list[tuple[Stage, list[PutIn]]], *, manifest_dir: Optional[Path] = None,
                source_dir: Optional[Path] = None, label: str = "generate-media", overwrite: bool = False):
    """:func:`put_in` for several batches at once (from :func:`plan_put_in_all`),
    as one step that one undo takes back.  Only the files that went in are
    marked put in (:meth:`Stage.mark_put_in`), with those whose place a better
    batch's file took in this step (left waiting, they could replace it
    later).  The others keep waiting.  With nothing to copy, the batches
    still note what was left out and what was deleted from their folder."""
    from .media_scan import LocalMediaFile, MediaScanReport, ScanMatch, import_media

    report = MediaScanReport(source_dir=source_dir or (plans[0][0].folder if plans else Path()))
    frontend = False
    by_source: dict[Path, PutIn] = {}   # wheels that share a Video folder share targets, too
    for stage, plan in plans:
        for p in plan:
            if p.action == "skip":
                continue
            frontend = frontend or p.item.system == FRONTEND
            by_source[p.source] = p
            kind = p.item.media if p.item.media in ("wheel", LAUNCH) else "video"
            report.matched.append(ScanMatch(
                local=LocalMediaFile(p.source, kind),
                system=p.item.system, game_name=p.item.game, score=1.0, target_path=p.target, bucket="matched",
                also_replaces=tuple(p.stills) if p.action == "replace" else ()))
    # Only HyperSpin's own clip may replace a file that isn't a stand-in.
    if frontend and len(report.matched) > 1:
        raise GenMediaError("HyperSpin's own No Video clip is put in by itself.")
    # With *overwrite* the plan's replacements of real media go ahead (a still
    # a video replaces too): import_media backs each up for undo.
    result = import_media(report, config, action="copy", overwrite=frontend or overwrite, manifest_dir=manifest_dir,
                          label=label)
    marks: dict[Path, list[placeholders.Placeholder]] = {}
    went_in: set[Path] = set()
    for source, target in result.imported:
        p = by_source[source]
        went_in.add(source)
        item = p.item
        if item.system == FRONTEND:
            continue
        if item.kind in STANDIN_KINDS:
            marks.setdefault(target.parent, []).append(placeholders.describe(target, item.kind, item.game))
        if item.media in ("video", "still"):
            # A stand-in under another extension (a .png beside the .mp4 that
            # came in) goes: HyperSpin could go on showing it.
            placeholders.remove(target.parent, ("clip", "picture"), [item.game], keep=[target])
    for folder, entries in marks.items():
        placeholders.record(folder, entries)
    manifest = result.manifest_path.name if result.manifest_path else ""
    for stage, plan in plans:
        stage.mark_put_in(manifest, [p.item for p in plan if p.source in went_in or p.better in went_in],
                          [p.item for p in plan if p.filled])
        stage.save()
    return result


def is_put_in(manifest: Path) -> bool:
    """Whether ``put_in`` wrote this import manifest."""
    try:
        label = json.loads(manifest.read_text(encoding="utf-8")).get("label", "")
    except (OSError, ValueError, AttributeError):
        return False
    return str(label).startswith("generate-media")


def last_put_in(manifest_dir: Optional[Path] = None) -> Optional[Path]:
    """The newest import manifest ``put_in`` wrote that undo can do something for."""
    from .media_scan import can_undo, list_manifests

    return next((p for p in reversed(list_manifests(manifest_dir)) if is_put_in(p) and can_undo(p)), None)


def describe_last_put_in(manifest_dir: Optional[Path] = None) -> dict:
    """What :func:`undo_put_in` would take back: ``files``, ``when``
    (YYYY-MM-DD HH:MM), and the ``batch`` ("" for several at once); ``{}``
    when there is nothing."""
    manifest = last_put_in(manifest_dir)
    if manifest is None:
        return {}
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        batch = str(data.get("label") or "").partition(": ")[2]
        source = Path(data.get("source_dir") or "")
        return {"files": len(data.get("imports") or []), "when": _when(str(data.get("timestamp") or "")),
                "batch": batch if source.name == batch else ""}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def undo_put_in(manifest_dir: Optional[Path] = None,
                manifest: Optional[Path] = None) -> Optional[tuple[Path, dict]]:
    """Take back the newest :func:`put_in`, or the one of *manifest*:
    ``(manifest, summary)``, or None when there is none.  Its staged files
    stay, and can be put in again."""
    from .media_scan import undo_import

    manifest = manifest or last_put_in(manifest_dir)
    if manifest is None:
        return None
    try:
        folder = Path(json.loads(manifest.read_text(encoding="utf-8")).get("source_dir") or "")
    except (OSError, ValueError):
        folder = Path()
    summary = undo_import(manifest)
    if summary["errors"]:
        return manifest, summary
    # One batch (its folder is the source), or every batch a put-in of them all took files from.
    if (folder / STAGE_FILE).is_file():
        try:
            stages = [Stage.load(folder)]
        except GenMediaError:
            stages = []
    elif folder != Path():
        stages = [s for s in list_stages(folder) if s.data.get("put_in_manifest") == manifest.name
                  or manifest.name in (s.data.get("put_in_files") or {})]
    else:
        stages = []
    for stage in stages:
        stage.mark_undone(manifest.name)
        try:
            stage.save()
        except OSError:
            pass
    return manifest, summary


def gone_files(data: dict) -> list[tuple[Path, bool]]:
    """The files a put-in's record (*data*, an import manifest) lists that are
    no longer there, taken out by hand: ``(path, whether undo brings back a
    file it replaced)``.  Undo has nothing to take out there."""
    pending = set(data.get("pending") or [])
    out = []
    for entry in data.get("imports") or []:
        if not isinstance(entry, dict) or not entry.get("dest") or entry["dest"] in pending:
            continue
        dest = Path(entry["dest"])
        if entry.get("action", "copy") in ("copy", "link") and not (dest.exists() or dest.is_symlink()):
            out.append((dest, bool(entry.get("backup") or entry.get("also_replaced"))))
    return out


def changed_files(data: dict) -> list[Path]:
    """The places a put-in's record (*data*) lists that hold another file now,
    or the one put in but changed: undo leaves those alone."""
    from .media_scan import changed_since_import

    pending = set(data.get("pending") or [])
    return [Path(entry["dest"]) for entry in data.get("imports") or []
            if isinstance(entry, dict) and entry.get("dest") and entry["dest"] not in pending
            and changed_since_import(entry)]


# ─── taking single games back out ─────────────────────────────────────────────

@dataclass
class PutInFile:
    """One file a put-in copied into HyperSpin's media, from that put-in's
    import manifest."""
    manifest: Path
    entry: dict
    when: str = ""      # when it was put in, as the manifest says
    title: str = ""     # the game's title when it was staged
    batch: str = ""     # the staged batch it came from, while that is still there
    later: str = ""     # a newer import (not a put-in) that put another file in its place: its manifest

    @property
    def system(self) -> str:
        return str(self.entry.get("system") or "")

    @property
    def game(self) -> str:
        return str(self.entry.get("game") or "")

    @property
    def dest(self) -> Path:
        return Path(self.entry["dest"])

    @property
    def backup(self) -> Optional[Path]:
        """The file it replaced, kept for undo."""
        return Path(self.entry["backup"]) if self.entry.get("backup") else None

    @property
    def also_replaced(self) -> list[Path]:
        """The files of another name it replaced (a still a video replaced),
        which undo puts back too."""
        return [Path(e["path"]) for e in self.entry.get("also_replaced") or () if isinstance(e, dict) and e.get("path")]

    @property
    def gone(self) -> bool:
        return not (self.dest.exists() or self.dest.is_symlink())

    @property
    def changed(self) -> bool:
        """Whether another file is in its place now, or it was changed: undo leaves it alone."""
        return bool(changed_files({"imports": [self.entry]}))

    def matches(self, pattern: str) -> bool:
        """Whether *pattern* names its game or title (:func:`name_matches`)."""
        return name_matches(pattern, self.game, self.title or self.game)


def _when(stamp: str) -> str:
    try:
        return datetime.strptime(stamp, "%Y%m%d_%H%M%S").strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return stamp


class _StagedTitles:
    """Each staged file's batch and game title, read from the batch's
    ``stage.json`` once per batch.  The manifest keeps only the game's name."""

    def __init__(self):
        self.batches: dict[Path, dict[str, str]] = {}

    def find(self, src: str) -> tuple[str, str]:
        """``(title, batch name)``, or empty ones once the batch is gone."""
        path = Path(src)
        # Staged files lie in <batch>\Media\<system>\Video or ...\Images\Wheel.
        for folder in list(path.parents)[3:5]:
            if folder not in self.batches and (folder / STAGE_FILE).is_file():
                try:
                    stage = Stage.load(folder)
                except GenMediaError:
                    continue
                self.batches[folder] = {item.file.lower(): item.title for item in stage.items}
            if folder in self.batches:
                rel = path.relative_to(folder).as_posix().lower()
                return self.batches[folder].get(rel, ""), folder.name
        return "", ""


def find_put_in_files(systems: Iterable[str], games: Iterable[str],
                      manifest_dir: Optional[Path] = None) -> list[PutInFile]:
    """The files put in for *games* (names or titles, * and ? wildcards) of
    *systems*, from any put-in that is still in, newest put-in first.

    Each place counts once, with the file there now: the newest put-in that
    filled it.  An older put-in's file for the same place isn't listed;
    taking the newer one out brings it back.  A place a later import (not a
    put-in) filled is listed with :attr:`PutInFile.later` set, and is left
    alone."""
    from .media_scan import list_manifests

    wanted = {s.strip().lower() for s in systems if s.strip()}
    patterns = [p for p in games if p.strip()]
    if not wanted or not patterns:
        return []
    newer: dict[str, tuple[str, bool]] = {}     # place -> (manifest, whether a put-in) of the newest import
    titles = _StagedTitles()
    out: list[PutInFile] = []
    for path in reversed(list_manifests(manifest_dir)):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        ours = str(data.get("label", "")).startswith("generate-media")
        when = _when(str(data.get("timestamp") or ""))
        for entry in reversed(data.get("imports") or []):
            if not isinstance(entry, dict) or not entry.get("dest"):
                continue
            place = os.path.normcase(os.path.normpath(str(entry["dest"])))
            later = newer.get(place)
            newer.setdefault(place, (path.name, ours))
            if not ours or str(entry.get("system") or "").lower() not in wanted:
                continue
            if later is not None and later[1]:
                continue    # a newer put-in filled it: that one is listed
            title, batch = titles.find(str(entry.get("src") or ""))
            found = PutInFile(path, entry, when, title, batch, later=later[0] if later else "")
            if any(found.matches(p) for p in patterns):
                out.append(found)
    return out


def undo_put_in_files(files: Iterable[PutInFile]) -> dict:
    """Take *files* (from :func:`find_put_in_files`) out of HyperSpin's media
    again and bring back what each replaced.  Each leaves its put-in's
    manifest, so a later undo of that whole put-in doesn't touch its place
    again; a manifest left with nothing in it goes.  A file that is already
    gone (taken out by hand) only leaves the manifest; one a later import
    replaced is left alone, and so is one changed or replaced since.  Both
    stay in the manifest.

    Returns ``{"reverted": n, "restored": [path], "gone": [path], "left":
    [PutInFile], "kept": [path], "notes": [text], "errors": [text]}``
    (``kept`` and ``notes`` as in :func:`~spindoctor.media_scan.undo_import`).  The staged files stay, and the batches
    stay put in: ``put-in BATCH --game GAME`` puts one back."""
    from .media_scan import undo_import

    summary: dict = {"reverted": 0, "restored": [], "gone": [], "left": [], "kept": [], "notes": [],
                     "errors": []}
    by_manifest: dict[Path, list[PutInFile]] = {}
    for f in files:
        if f.later:
            summary["left"].append(f)
        else:
            by_manifest.setdefault(f.manifest, []).append(f)
    for manifest, group in by_manifest.items():
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            summary["errors"].append(f"Couldn't read the undo record {manifest.name}: {exc}")
            continue
        wanted = {str(f.entry["dest"]) for f in group}
        entries = [e for e in data.get("imports") or [] if isinstance(e, dict) and e.get("dest") in wanted]
        if not entries:
            continue
        gone = {str(dest) for dest, _replaced in gone_files({**data, "imports": entries})}
        # The one undo every import has, on a record of only these entries.  It
        # isn't named import-*, so no undo ever lists it.
        part = manifest.with_name("undo-" + manifest.name)
        try:
            checkpoint(part, {**data, "imports": entries,
                              "pending": [d for d in data.get("pending") or [] if d in wanted]})
        except OSError as exc:
            summary["errors"].append(f"Couldn't write {part.name}: {exc}")
            continue
        result = undo_import(part)
        summary["errors"] += result["errors"]
        summary["notes"] += result.get("notes", [])
        summary["kept"] += result.get("kept", [])
        left: dict[str, dict] = {}
        if part.exists():   # what it couldn't undo, or left alone, stays listed in it
            try:
                left = {str(e.get("dest")): e for e in json.loads(part.read_text(encoding="utf-8")).get("imports", [])}
            except (OSError, ValueError, AttributeError):
                left = {e["dest"]: e for e in entries}
            try:
                part.unlink()
            except OSError:
                pass
        done = [e for e in entries if e["dest"] not in left]
        summary["reverted"] += result["reverted"]
        summary["gone"] += [Path(e["dest"]) for e in done if e["dest"] in gone]
        summary["restored"] += [Path(e["dest"]) for e in done if e.get("backup")]
        summary["restored"] += [Path(r["path"]) for e in done for r in e.get("also_replaced") or ()]
        out = {e["dest"] for e in done}
        data["imports"] = [left.get(str(e.get("dest")), e) if isinstance(e, dict) else e
                           for e in data.get("imports") or [] if not (isinstance(e, dict) and e.get("dest") in out)]
        data["pending"] = [d for d in data.get("pending") or [] if d not in out]
        try:
            if data["imports"]:
                checkpoint(manifest, data)
            else:
                manifest.unlink()
        except OSError as exc:
            # The files are out but the manifest still lists them: a later undo
            # finds them gone and restores the same backups, so keep those.
            summary["errors"].append(f"Couldn't update the undo record {manifest.name}: {exc}")
            continue
        for entry in done:
            for backup in [entry.get("backup")] + [r.get("backup") for r in entry.get("also_replaced") or ()]:
                if backup:
                    try:
                        Path(backup).unlink()
                    except OSError:
                        pass
        backup_dir = manifest.with_suffix(".files")
        if not data["imports"] and backup_dir.is_dir():
            shutil.rmtree(backup_dir, ignore_errors=True)
    return summary


# ─── taking stand-ins out ─────────────────────────────────────────────────────

def standin_folders(config: Config, systems: Iterable[str]) -> list[tuple[str, Path]]:
    """``(system, folder)`` for every media folder of *systems* that can hold
    stand-ins, each folder once."""
    out: list[tuple[str, Path]] = []
    seen: set[Path] = set()
    for system in systems:
        ini = _read_rl_ini(Path(config.hyperspin_dir) / "Settings" / f"{system}.ini")
        redirect = ini.get("video defaults", {}).get("path", "").strip().strip('"').strip()
        folders = [config.media_dir / system / "Images" / "Wheel", config.media_dir / system / "Video"]
        if redirect:
            folders.append(Path(redirect))
        for folder in folders:
            if folder not in seen:
                seen.add(folder)
                out.append((system, folder))
    return out
