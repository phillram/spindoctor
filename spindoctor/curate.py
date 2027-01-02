"""Region/version curation — pick the best ROM per game and retire the rest.

Where ``find-dupes`` only reports collisions, ``curate`` actively chooses a
preferred variant per normalized title and groups the losers as candidates for
archiving or deletion.

Files are versions of one game when their names match without their tags. The
disks, sides and tracks of a game are not: "(Disk 2)" is only compared with the
"(Disk 2)" of another region or revision. The disks of one region are chosen
together, and another region's only go when the chosen one has them all.

Selection rules (priority order):

  1. A copy the wheel's database lists: HyperSpin starts a game by that name,
     so retiring it would leave a wheel entry that doesn't start.
  2. A disc whose tracks are all there, and a region that has every disk.
  3. Exclude prototypes/demos/betas (unless ``prefer_no_proto=False``).
  4. Hacks, bad dumps, trainers and pirate copies only when there is nothing else.
  5. Pick the highest-priority region: the first one in the order
     :func:`region_order` gives that any candidate matches, short codes such as
     ``(U)`` included. Untagged ROMs come after those.
  6. Within the preferred region, prefer the highest revision label
     (``"Rev 2"`` > ``"Rev 1"`` > ``"Rev B"`` > no revision), then the highest version
     (``"v1.10"`` > ``"v1.2"`` > no version). Pass ``prefer_revision_latest=False``
     to invert this.
  7. The newest translation, a verified ``[!]`` dump, then the lexicographic
     filename for determinism.

Never retired: an ignored game, a file named in ``config.curate_keep_files``
(unticked in the GUI's preview), a copy that another wheel with the same ROM
folder lists, a translation in favor of the original, and a game whose tags name
another publisher (see :func:`_by_game`).

Apply / undo mirrors :mod:`spindoctor.misplaced` and :mod:`spindoctor.migrate`:
each ``apply_curation`` writes a JSON manifest under
``~/.spindoctor/curation/`` so the action can be reversed in one command.
"""
from __future__ import annotations

import json
import os
import re
import shutil
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from ._utils import move_no_replace, numbered_path_key, unique_path
from ._undo import begin_step, complete_step, finish_undo, read_record, undo_entries
from typing import Iterable, Optional

from .audit import RomPathIndex, find_system_roms, keeps_title_case
from .config import CONFIG_DIR, Config
from .discs import SHEET_EXTENSIONS, sheet_is_whole, sheet_parts
from .romutils import normalize, parse_variant, piece_of_game


CURATION_DIR = CONFIG_DIR / "curation"
MANIFEST_PREFIX = "curate-"
RETIRED_SUBFOLDER = "_retired"

DEFAULT_REGION_PREFERENCES: list[str] = ["USA", "World", "Europe", "Japan"]

# A (tag) or [tag] of a file name, and the words in one that mark a release
# that isn't the final game: "(Beta 2)", "(USA, Proto)", "(demo-playable)".
_TAG = re.compile(r"[(\[]([^)\]]*)[)\]]")
_PROTO_WORD = re.compile(r"\b(?:proto(?:type)?|demo|sample|promo|beta|alpha)s?(?![a-z])", re.IGNORECASE)
# What follows "Rev" in a tag: "2", "1.1", "1a", "B", and "ision 2" of "Revision 2".
_REVISION_LABEL = re.compile(r"(?:ision\b)?[\s.]*(\d[\d.]*(?:[a-z](?![a-z]))?|[a-z]{1,2}\d*(?![a-z]))")

# Region codes in file names ("(U)", "(US)", "(JUE)") and in a --regions list.
_REGION_CODES = {
    "u": ("USA",), "us": ("USA",), "e": ("Europe",), "eu": ("Europe",), "eur": ("Europe",),
    "j": ("Japan",), "jp": ("Japan",), "jpn": ("Japan",), "w": ("World",),
    "ue": ("USA", "Europe"), "ju": ("Japan", "USA"), "je": ("Japan", "Europe"),
    "jue": ("Japan", "USA", "Europe"), "uk": ("UK", "Europe"),
    "f": ("France",), "g": ("Germany",), "i": ("Italy",), "s": ("Spain",), "k": ("Korea",),
}
# A bad, hacked, overdumped, pirated, trained or fixed copy: GoodTools' "[b1]",
# "[h1C]" and "[hIR]", TOSEC's "[u]", "[cr Group]" and "[t +3 Group]", and the same
# in words. "[a1]" is another good dump, and "[fr]" a language.
_ALTERED_TAG = re.compile(r"(?:(?:[bhoptfumv]|cr)(?:_?\d+[A-Za-z]?)?(?: .*)?|h[A-Z]\w*)$")
_ALTERED_WORD = re.compile(r"\b(?:hack(?:ed)?|bootleg|pirate|trainer|cracked|bad dump|overdump)\b", re.IGNORECASE)
# "[T+Eng1.1_Group]", "[T-En by Group]", "[tr en]", "(Translated)".
_TRANSLATION = re.compile(r"(?:T[+-]\s*|tr\s+)([A-Za-z]{2})|.*\btranslat(?:ed|ion)\b", re.IGNORECASE)
_TRANSLATION_VERSION = re.compile(r"\[T([+-])\s*(?:[^\]]*?\bv\.?\s*|[A-Za-z]+\s*)(\d[\d.]*)", re.IGNORECASE)
# Tags in words that say nothing about which game it is.
_EDITION_WORD = re.compile(
    r"\b(?:unl|unlicensed|re-?print|re-?release|alt|alternate|enhanced|compatible|virtual console|"
    r"switch online|wii|gamecube|ntsc|pal|secam|mpal|aftermarket|made in|version|edition|disk writer|"
    r"collection|museum|classics?|anniversary|archives?|greatest hits|platinum|budget|"
    r"rev(?:ision)?[\s._]*(?:\d[\w.]*|[a-z])?|prg\s*\d+|[a-z]{2,5}[-_ ]?\d{3,}|"
    r"dis[ck]|side|track|tape|cassette|cartridge|part)\b", re.IGNORECASE)
_UNLICENSED = re.compile(r"\((?:unl|unlicensed)\)", re.IGNORECASE)
# Countries romutils has no region for.
_COUNTRY = re.compile(
    r"(?:Canada|Latin America|Mexico|Argentina|Portugal|Greece|Austria|Switzerland|Belgium|Ireland|"
    r"United Kingdom|UK|New Zealand|South Africa|India|Hong Kong|Singapore|Israel|Turkey|Hungary|"
    r"Czech(?: Republic)?|Croatia|Unknown)\b", re.IGNORECASE)
_LANGUAGES = re.compile(r"[A-Za-z]{2}(?:-[A-Za-z]{2,4})?(?:\s*[,+]\s*[A-Za-z]{2}(?:-[A-Za-z]{2,4})?)*$")


# ─── data classes ─────────────────────────────────────────────────────────────


@dataclass
class CurationGroup:
    """One normalized title with multiple variants — keep one, retire the rest."""
    title: str
    keep: Path
    retire: list[Path] = field(default_factory=list)
    reasons: dict[str, str] = field(default_factory=dict)
    # Would be retired, but the user unticked them in the GUI's preview.
    spared: list[Path] = field(default_factory=list)
    # {a disc's track or a playlist's disc: the sheet it goes with}
    part_of: dict[Path, Path] = field(default_factory=dict)


# ─── selection scoring ────────────────────────────────────────────────────────


def _is_prototype(info: dict) -> bool:
    """Return True if a tag in the file name marks this ROM as proto-class.

    Only tags count, not the title: "Demon's Crest" and "Street Fighter Alpha"
    are finished games.
    """
    return any(_PROTO_WORD.search(tag) for tag in _TAG.findall(info.get("base") or ""))


def region_order(regions: Iterable[str], config: Config) -> list[str]:
    """*regions* first, then the rest of the usual order.

    With only Europe picked, a game without a European copy still goes by the
    usual order instead of by the alphabet, which put Japan before USA.
    """
    out: list[str] = []
    for region in [*regions, *(config.region_preferences or []), *DEFAULT_REGION_PREFERENCES]:
        name = _region_names(region)[0]
        if name.casefold() not in {r.casefold() for r in out}:
            out.append(name)
    return out


def _region_names(region: str) -> tuple[str, ...]:
    return _REGION_CODES.get(region.strip().lower(), (region.strip(),))


def _regions(info: dict) -> list[str]:
    """The regions in the file name's tags, short codes written out."""
    names = [name for region in info.get("regions") or [] for name in _region_names(region)]
    for tag in re.findall(r"\(([^)]*)\)", info.get("base") or ""):    # "[u]" is an underdump
        pieces = [piece.strip().lower() for piece in re.split(r"[,+/&-]", tag)]
        if all(piece in _REGION_CODES for piece in pieces):
            names += [name for piece in pieces for name in _REGION_CODES[piece]]
    return list(dict.fromkeys(names))


def _is_altered(info: dict) -> bool:
    base = info.get("base") or ""
    return (any(_ALTERED_TAG.match(tag) for tag in info.get("tags") or [])
            or any(_ALTERED_WORD.search(tag) for tag in _TAG.findall(base)))


def _translation(name: str) -> str:
    """The language a translation's tag names ("en"), "other" for one that names
    none, or "" for a file that is no translation."""
    for tag in _TAG.findall(name):
        match = _TRANSLATION.match(tag.strip())
        if match:
            return (match.group(1) or "other").lower()
    return ""


def _naming_tags(name: str) -> frozenset:
    """The ``(tags)`` of *name* that may say which game it is: "(Tengen)", and
    not a region, a language, a revision, a date or a kind of release."""
    out = set()
    for tag in re.findall(r"\(([^)]*)\)", name):
        tag = tag.strip()
        regions = [piece.strip() for piece in tag.split(",")]
        if (not re.search(r"[A-Za-z]{3}", tag) or _LANGUAGES.match(tag) or _EDITION_WORD.search(tag)
                or _COUNTRY.match(tag) or _PROTO_WORD.search(tag) or _ALTERED_WORD.search(tag) or _TRANSLATION.match(tag)
                or parse_variant(f"x ({tag})")["regions"] or _region_names(regions[0]) != (regions[0],)
                or re.match(r"v\s*\d", tag, re.IGNORECASE)):
            continue
        out.add(tag.casefold())
    return frozenset(out)


def _region_rank(regions: list[str], preferences: list[str]) -> int:
    """Lowest index in *preferences* that any region matches.

    Returns ``len(preferences)`` when nothing matches — i.e. last place.
    Comparison is case-insensitive and matches whole region tokens.
    """
    if not regions:
        # Untagged: treat as last-resort, but ahead of "no match" so a ROM
        # with explicit foreign region tags doesn't beat an untagged one
        # when the user's preferences are exhausted.
        return len(preferences)
    lowered = {r.strip().lower() for r in regions}
    for i, pref in enumerate(preferences):
        if pref.strip().lower() in lowered:
            return i
    return len(preferences) + 1


def _label_parts(label: str) -> tuple[int, ...]:
    """*label* as numbers, part by part, so ``1.10`` is newer than ``1.2``,
    ``1.0b`` than ``1.0a`` and ``B`` than ``A``.

    All numbers and one length, so that a key can be negated for "latest
    first" and ``1`` equals ``1.0``.
    """
    parts = []
    for part in re.findall(r"\d+|[a-z]+", label.lower()):
        if part.isdigit():
            parts.append(int(part))
        else:
            number = 0
            for letter in part:
                number = number * 27 + ord(letter) - ord("a") + 1
            parts.append(number)
    return tuple((parts + [0] * 5)[:5])


def _revision_rank(revision: Optional[str]) -> tuple[int, ...]:
    """Sortable key for revision strings — higher = newer.

    ``"Rev 2"`` > ``"Rev 1.1"`` > ``"Rev 1"`` > ``"Rev B"`` > ``"Rev A"`` > no
    revision.
    """
    if not revision:
        return (-1, *_label_parts(""))
    label = _REVISION_LABEL.match(revision.strip().lower())
    if not label:
        return (0, *_label_parts(""))
    return (1 if label.group(1)[0].isdigit() else 0, *_label_parts(label.group(1)))


def _version_rank(version: Optional[str]) -> tuple[int, ...]:
    """Sortable key for ``(v1.1)`` tags — higher = newer, no version lowest."""
    return _label_parts(version) if version else (-1, 0, 0, 0, 0)


def _translation_rank(name: str) -> tuple[int, ...]:
    """Sortable key for "[T+Eng1.1_Group]" tags: higher is newer. ``T-`` marks a
    translation that a newer one replaced."""
    match = _TRANSLATION_VERSION.search(name)
    if not match:
        return (0 if re.search(r"\[T-", name) else 1, *_label_parts(""))
    return (int(match.group(1) == "+"), *_label_parts(match.group(2)))


def _score(info: dict, preferences: list[str], prefer_revision_latest: bool) -> tuple:
    """Lower score wins: region, revision, version, the newest translation, a
    verified dump, filename."""
    region = _region_rank(_regions(info), preferences)
    base = info.get("base") or ""
    program = re.search(r"\(PRG\s*(\d+)\)", base, re.IGNORECASE)     # GoodNES writes revisions so
    revision = _revision_rank(info.get("revision") or (program and program.group(1)))
    version = _version_rank(info.get("version"))
    if prefer_revision_latest:  # the lowest score wins, so the newest has to be lowest
        revision = tuple(-n for n in revision)
        version = tuple(-n for n in version)
    translation = tuple(-n for n in _translation_rank(base))
    verified = "!" in (info.get("tags") or [])
    return (region, revision, version, translation, not verified, base.lower())


def _explain(info: dict, preferences: list[str]) -> str:
    """One-line human-readable reason describing why this ROM placed where it did."""
    regions = _regions(info)
    rev = info.get("revision")
    parts: list[str] = []
    if regions:
        parts.append(", ".join(regions))
    else:
        parts.append("no region in its name")
    if rev:
        parts.append(f"revision {rev}")
    if info.get("version"):
        parts.append(f"version {info['version']}")
    rank = _region_rank(regions, preferences)
    if rank < len(preferences):
        parts.append(f"number {rank + 1} in the order of regions")
    if _is_altered(info):
        parts.append("hack, bad dump, or other altered copy")
    return "; ".join(parts)


# ─── curation ─────────────────────────────────────────────────────────────────


@dataclass
class _Copy:
    """One copy of a game: a ROM, or a disc's sheet or playlist with its files."""
    files: list[Path]       # the sheet first
    names: set[str]         # of all the files, lower-cased and without extension
    info: dict
    piece: str
    listed: bool = False
    proto: bool = False
    broken: bool = False    # a track or disc its sheet names is missing
    score: tuple = ()

    @property
    def path(self) -> Path:
        return self.files[0]

    @property
    def rank(self) -> tuple:
        return (not self.listed, self.broken, self.proto, _is_altered(self.info), self.score)


class _Sheets:
    """The disc sheets and playlists in *folders*, each read once, and which
    files each one is made of. Also those whose type the system's list of file
    types lacks: a ``.bin`` is half a game without the ``.cue`` beside it."""

    def __init__(self, folders: Iterable[Path]):
        self.parts: dict[str, list[Path]] = {}
        self._owners: dict[str, list[Path]] = defaultdict(list)
        self._by_name: dict[str, list[Path]] = defaultdict(list)
        for folder in folders:
            for name in sorted(os.listdir(folder)):
                if os.path.splitext(name)[1].lower() in SHEET_EXTENSIONS:
                    sheet = folder / name
                    self._by_name[self._key(sheet)].append(sheet)
                    self.parts[_same(sheet)] = sheet_parts(sheet)
                    for part in self.parts[_same(sheet)]:
                        self._owners[_same(part)].append(sheet)

    @staticmethod
    def _key(path: Path) -> str:
        return _same(path.with_suffix("")).casefold()

    def tops(self, path: Path) -> list[Path]:
        """What *path* is started by: the playlist or sheet it is part of (two
        sheets can share a track), or itself."""
        tops, queue, seen = [], [path], {_same(path)}
        while queue:
            here = queue.pop(0)
            owners = self._owners.get(_same(here), [])
            if not owners:
                tops.append(here)
            queue += [owner for owner in owners if _same(owner) not in seen]
            seen.update(_same(owner) for owner in owners)
        return tops or [path]

    def files(self, top: Path) -> list[Path]:
        """*top* and everything it is made of, with other sheets of its name."""
        found = {_same(top): top}
        queue = [top, *(self._by_name.get(self._key(top), []) if _same(top) in self.parts else [])]
        while queue:
            here = queue.pop(0)
            found.setdefault(_same(here), here)
            queue += [part for part in self.parts.get(_same(here), []) if _same(part) not in found]
        return list(found.values())


def curate_system(
    system_name: str,
    config: Config,
    preferences: Optional[list[str]] = None,
    prefer_revision_latest: bool = True,
    prefer_no_proto: bool = True,
    rom_index: Optional[RomPathIndex] = None,
) -> list[CurationGroup]:
    """Return curation groups for *system_name*.

    Each returned :class:`CurationGroup` represents one normalized title with
    at least two variants — single-variant titles are dropped (nothing to
    retire). The ``keep`` field is the chosen ROM; ``retire`` lists every
    other variant; ``reasons`` maps each filename to a short explanation.

    A PC games wheel has none: its files are programs, and a ``Config.exe`` in
    two games' folders is part of each, not two versions of one game.
    """
    if keeps_title_case(system_name):
        return []
    rom_index = rom_index if rom_index is not None else RomPathIndex(config)
    prefs = region_order(preferences or [], config)
    # Where RocketLauncher looks (its Rom_Path and Rom_Extension), as audit does.
    # A game kept in its own subfolder (<name>\\<name>.cue) is left alone: moving
    # the one file would strand the rest of the folder.
    roms = [info.path for info in find_system_roms(system_name, config, rom_index=rom_index).roms.values()
            if info.path.parent.name.lower() != info.name.lower()]
    folders = list(dict.fromkeys(path.parent for path in roms))
    sheets = _Sheets(folders)
    listed = _listed_names(system_name, config)
    elsewhere: set[str] = set()
    for user in dict.fromkeys(user for folder in folders for user in rom_index.users(folder)):
        if user.casefold() != system_name.casefold():
            elsewhere |= _listed_names(user, config)
    ignored = config.ignored_names(system_name)
    unticked = {name.casefold() for name in config.curate_keep_files.get(system_name, [])}

    copies: dict[str, _Copy] = {}
    titles: dict[tuple[str, str, bool], list[_Copy]] = defaultdict(list)
    for top in (top for path in roms for top in sheets.tops(path)):
        if _same(top) in copies:
            continue
        copy = _Copy(files=sheets.files(top), names=set(), info=parse_variant(top.stem), piece=piece_of_game(top.stem))
        for path in copy.files:
            copy.names.add(path.stem.casefold())
            copies[_same(path)] = copy
        copy.listed = not copy.names.isdisjoint(listed)
        copy.proto = prefer_no_proto and _is_prototype(copy.info)
        copy.score = _score(copy.info, prefs, prefer_revision_latest)
        if normalize(top.stem):
            titles[normalize(top.stem), _translation(top.stem), bool(copy.piece)].append(copy)
    # A translation may be of some disks only, and then needs the original's others.
    translated = {(title, tuple(_regions(copy.info)))
                  for (title, language, pieces), same_title in titles.items() if language and pieces
                  for copy in same_title}

    out: list[CurationGroup] = []
    going: list[tuple[CurationGroup, _Copy]] = []
    for (title, language, pieces), same_title in titles.items():
        for members in [same_title] if pieces else _by_game(same_title):
            # The disks of one region belong together; any other file is on its own.
            sets: dict[object, list[_Copy]] = defaultdict(list)
            for copy in members:
                sets[tuple(_regions(copy.info)) if pieces else copy.path].append(copy)
            sets = {key: some for key, some in sets.items()
                    if not any(copy.names & ignored for copy in some)}
            if sum(map(len, sets.values())) < 2:
                continue
            keep, others = _choose(list(sets.values()))
            groups = {}
            for piece, kept in keep.items():
                groups[piece] = CurationGroup(title=f"{title} ({piece})" if piece else title, keep=kept.path)
                note = _explain(kept.info, prefs)
                if kept.listed and not all(copy.listed for copy in members if copy.piece == piece):
                    note = f"the wheel lists this one; {note}"
                groups[piece].reasons[kept.path.name] = f"keep — {note}"
            for some in others:
                if (any(copy.names & elsewhere for copy in some)
                        or pieces and not language and (title, tuple(_regions(some[0].info))) in translated):
                    continue
                spared = any(path.name.casefold() in unticked for copy in some for path in copy.files)
                for copy in some:
                    group, kept = groups[copy.piece], keep[copy.piece]
                    note = _explain(copy.info, prefs)
                    if copy.proto:
                        note = f"prototype/demo/beta; {note}"
                    if copy.broken:
                        note = f"a track or disc is missing; {note}"
                    if copy.listed:
                        note = f"the wheel lists this one too, and that entry won't start any more; {note}"
                    elif pieces and copy.rank < kept.rank:
                        note = f"the other discs of {kept.path.stem} are the better set; {note}"
                    elif kept.listed:
                        note = f"not in the wheel, which lists {kept.path.stem}; {note}"
                    group.reasons[copy.path.name] = f"retire — {note}"
                    for path in copy.files[1:]:
                        group.part_of[path] = copy.path
                        group.reasons[path.name] = f"retire — part of {copy.path.name}"
                    if spared:
                        group.spared += [path for path in copy.files if path not in group.spared]
                    else:
                        going.append((group, copy))
            out += groups.values()

    # A disc game goes with its tracks (an .m3u with its discs and their
    # tracks), unless a game that stays uses the same file.
    gone = {_same(path) for _group, copy in going for path in copy.files}
    leaving = {id(copy) for _group, copy in going}
    staying = {_same(path) for copy in copies.values() if id(copy) not in leaving for path in copy.files}
    staying |= {_same(part) for sheet, parts in sheets.parts.items() if sheet not in gone for part in parts}
    for group, copy in going:
        for path in copy.files:
            if _same(path) in staying or path in group.retire:
                continue
            group.retire.append(path)
    out = [group for group in out if group.retire or group.spared]
    for group in out:
        group.retire.sort(key=lambda p: p.name.lower())
        group.spared.sort(key=lambda p: p.name.lower())
    out.sort(key=lambda g: g.title)
    return out


def find_extra_copies(
    config: Config, systems: Iterable[str], **options,
) -> tuple[list[tuple[str, CurationGroup]], dict[str, str]]:
    """What :func:`curate_system` finds in each of *systems*, with *options*.

    Returns ``(system, group)`` pairs, and why for each system that can't be read.
    """
    rom_index = RomPathIndex(config)
    found: list[tuple[str, CurationGroup]] = []
    unread: dict[str, str] = {}
    for system in systems:
        try:
            found += [(system, group) for group in curate_system(system, config, rom_index=rom_index, **options)]
        except (OSError, ValueError) as exc:
            unread[system] = str(exc)
    return found, unread


def _choose(sets: list[list[_Copy]]) -> tuple[dict[str, _Copy], list[list[_Copy]]]:
    """Of the *sets* of copies of one game (a region's disks, or a single file),
    what to keep, by piece, and the copies that may go, set by set."""
    for some in sets:
        for copy in some:
            copy.broken = not all(sheet_is_whole(path) for path in copy.files if path.suffix.lower() in SHEET_EXTENSIONS)
    pieces = {copy.piece for some in sets for copy in some}
    best = []
    for some in sets:
        chosen: dict[str, _Copy] = {}
        for copy in sorted(some, key=lambda c: c.rank):
            chosen.setdefault(copy.piece, copy)
        best.append(chosen)

    def rank(chosen: dict[str, _Copy]) -> tuple:
        copies = chosen.values()
        return (not any(c.listed for c in copies), any(c.broken for c in copies), len(pieces) - len(chosen),
                any(c.proto for c in copies), any(_is_altered(c.info) for c in copies), min(c.score for c in copies))

    keep = min(best, key=rank)
    whole = not any(copy.broken for copy in keep.values())
    others = []
    for some, chosen in zip(sets, best):
        if chosen is keep:
            some = [copy for copy in some if copy is not keep[copy.piece]]
        elif not chosen.keys() <= keep.keys():
            continue
        # A disc with a missing track doesn't replace one that has them all.
        some = [copy for copy in some if whole or copy.broken]
        if some:
            others.append(some)
    return keep, others


def _same(path: Path) -> str:
    return os.path.normcase(str(path))


def _listed_names(system_name: str, config: Config) -> set[str]:
    """The games in *system_name*'s wheel, lower-cased. Raises what
    :func:`spindoctor.database.load_database` raises: without the list, the copy
    the wheel uses could be the one retired."""
    from .database import read_games

    if not config.hyperspin_dir:
        return set()
    return {name.strip().casefold() for name in read_games(system_name, config.databases_dir).games}


def _by_game(members: list[_Copy]) -> list[list[_Copy]]:
    """*members*, which share a title, split by game.

    "Block Drop (Tengen)" and "Block Drop (Nintendo)" are different games. A
    single such tag only tells when it comes with "(Unl)" or without a region:
    "(USA) (Namco)" is a version of "(USA)".
    """
    by_tags: dict[frozenset, list[_Copy]] = defaultdict(list)
    for copy in members:
        by_tags[_naming_tags(copy.path.stem)].append(copy)
    tagged = [tags for tags in by_tags if tags]
    if len(tagged) < 2 and all(_regions(copy.info) and not _UNLICENSED.search(copy.path.stem)
                               for tags in tagged for copy in by_tags[tags]):
        return [members]
    return list(by_tags.values())


def limit_to(groups: Iterable[CurationGroup], files: Iterable[str]) -> tuple[list[CurationGroup], list[Path]]:
    """*groups* with only the retirements named in *files*, and the files named
    there that stay. A disc game needs all its files named: part of it would
    leave a disc that doesn't start."""
    wanted = {_same(Path(f)): Path(f) for f in files}
    out = []
    for group in groups:
        left = {group.part_of.get(path, path) for path in group.retire if _same(path) not in wanted}
        retire = [path for path in group.retire if group.part_of.get(path, path) not in left]
        for path in retire:
            del wanted[_same(path)]
        if retire:
            out.append(replace(group, retire=retire))
    return out, list(wanted.values())


# ─── apply / undo ─────────────────────────────────────────────────────────────


@dataclass
class CurationResult:
    archived: list[tuple[Path, Path]] = field(default_factory=list)
    deleted: list[Path] = field(default_factory=list)
    skipped: list[tuple[Path, str]] = field(default_factory=list)


def apply_curation(
    groups: Iterable[CurationGroup],
    config: Config,
    system_name: str,
    action: str = "archive",
    manifest_dir: Optional[Path] = None,
    run_id: str = "",
) -> tuple[CurationResult, Optional[Path]]:
    """Execute the retire actions for *groups*.

    ``action`` is ``"archive"`` (move to a ``_retired`` folder beside each file) or
    ``"delete"`` (unlink permanently — no undo possible). Returns a
    :class:`CurationResult` and the manifest path (None if nothing was applied
    or action is delete).

    *run_id* ties together the manifests of one run over several systems, so
    :func:`latest_run_manifests` finds them all.

    A file only goes while the copy to keep is there, and a disc's tracks only
    once their sheet went.
    """
    if action not in ("archive", "delete"):
        raise ValueError(f"action must be 'archive' or 'delete', got: {action!r}")

    result = CurationResult()
    entries: list[dict] = []

    out_dir = manifest_dir or CURATION_DIR
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    manifest_path = unique_path(out_dir / f"{MANIFEST_PREFIX}{stamp}.json")
    data = {"timestamp": stamp, "system": system_name, "action": action, "moves": entries}
    if run_id:
        data["run"] = run_id

    try:
        for group in groups:
            stuck: set[Path] = set()
            for path in sorted(group.retire, key=lambda p: p in group.part_of):
                if not path.exists():
                    result.skipped.append((path, "source missing"))
                    continue
                if not _stays(group.keep, path):
                    result.skipped.append((path, f"left where it is: {group.keep.name}, the copy to keep, is gone"))
                    continue
                if group.part_of.get(path) in stuck:
                    result.skipped.append((path, f"left with {group.part_of[path].name}"))
                    continue
                if action == "delete":
                    try:
                        path.unlink()
                        result.deleted.append(path)
                    except OSError as e:
                        stuck.add(path)
                        result.skipped.append((path, f"delete failed: {e}"))
                    continue

                # archive, beside the file: a ROM folder RocketLauncher uses may
                # be anywhere (another drive), not under roms_dir
                dest = path.parent / RETIRED_SUBFOLDER / path.name
                if dest.exists():
                    stuck.add(path)
                    result.skipped.append((path, f"target exists: {dest}"))
                    continue
                entry = {
                    "src": str(path), "dest": str(dest),
                    "title": group.title, "kept": str(group.keep),
                }
                begin_step(manifest_path, data, "moves", entry)
                try:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(path), str(dest))
                except OSError as e:
                    stuck.add(path)
                    result.skipped.append((path, f"move failed: {e}"))
                    continue
                result.archived.append((path, dest))
                complete_step(manifest_path, data, entry)
    except KeyboardInterrupt:
        # The current intent and every earlier move are already on disk.
        raise

    if not entries:
        return result, None
    return result, manifest_path


def _stays(keep: Path, going: Path) -> bool:
    """Whether *keep* is a file, and not the one *going* under another name."""
    try:
        return keep.is_file() and not os.path.samefile(keep, going)
    except OSError:
        return False


def undo_curation(manifest_path: Path) -> dict:
    """Reverse the archive moves recorded in *manifest_path*.

    Delete-action manifests are not produced by :func:`apply_curation`, so
    the only thing this needs to handle is the archive case. Raises
    ``ValueError``, before anything moves, when the manifest is damaged.
    """
    data = read_record(manifest_path, "moves", ("src", "dest"))
    summary: dict = {"reverted": 0, "errors": []}
    completed = set()
    entries = list(undo_entries(data, "moves", completed, summary["errors"]))
    for entry in reversed(entries):
        src = Path(entry["src"])
        dest = Path(entry["dest"])
        try:
            if not dest.exists():
                summary["errors"].append(f"missing during undo: {dest}")
                continue
            move_no_replace(dest, src)
            summary["reverted"] += 1
            completed.add(entry["dest"])
        except OSError as e:
            summary["errors"].append(f"could not revert {dest} -> {src}: {e}")

    # If the _retired folder is now empty, clean it up.
    if data.get("moves"):
        try:
            retired_parent = Path(data["moves"][0]["dest"]).parent
            if retired_parent.exists() and not any(retired_parent.iterdir()):
                retired_parent.rmdir()
        except OSError:
            pass

    finish_undo(manifest_path, data, "moves", completed, summary["errors"])
    return summary


# ─── manifest helpers ─────────────────────────────────────────────────────────


def list_manifests() -> list[Path]:
    """Return curation manifests sorted oldest -> newest."""
    if not CURATION_DIR.exists():
        return []
    return sorted(CURATION_DIR.glob(f"{MANIFEST_PREFIX}*.json"), key=numbered_path_key)


def find_latest_manifest() -> Optional[Path]:
    manifests = list_manifests()
    return manifests[-1] if manifests else None


def latest_run_manifests(system: str = "") -> list[Path]:
    """The manifests the most recent run left, newest first: one per system
    that run curated.

    With *system*, only that system's newest manifest, whichever run it is
    from.  Manifests from older versions don't say which run they belong to,
    so each counts as a run of its own.
    """
    if system:
        newest_first = reversed(list_manifests())
        return next(([m] for m in newest_first
                     if manifest_summary(m)["system"].casefold() == system.casefold()), [])
    latest = find_latest_manifest()
    if latest is None:
        return []
    run = manifest_summary(latest)["run"]
    if not run:
        return [latest]
    return [m for m in reversed(list_manifests()) if manifest_summary(m)["run"] == run]


def parse_regions(value: str) -> list[str]:
    """Split a comma-separated region string into a clean preference list."""
    return [r.strip() for r in value.split(",") if r.strip()]


def manifest_summary(path: Path) -> dict:
    """Best-effort metadata read for a manifest — used by --list-manifests."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"timestamp": "", "system": "", "action": "", "count": 0, "run": ""}
    return {
        "timestamp": data.get("timestamp", ""),
        "system": data.get("system", ""),
        "action": data.get("action", ""),
        "count": len(data.get("moves", [])),
        "run": data.get("run", ""),
    }


def describe_manifest(path: Path) -> str:
    """What undoing *path* brings back: "NES, 12 file(s) archived 2026-06-12 10:15"."""
    info = manifest_summary(path)
    try:
        when = datetime.strptime(info["timestamp"], "%Y%m%d_%H%M%S").strftime("%Y-%m-%d %H:%M")
    except ValueError:
        when = "on an unknown date"
    return f"{info['system'] or 'unknown system'}, {info['count']} file(s) archived {when}"
