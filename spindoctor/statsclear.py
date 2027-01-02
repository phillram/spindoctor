"""Clear chosen wheels or games from RocketLauncher's play statistics.

``scrub --stats`` deletes every statistics file.  This module edits them
instead, so a cabinet can drop test launches and keep the games it played:

* game sections matching the selection are taken out of each wheel's file;
* that wheel's ``System_Total_Played_Time`` becomes the sum of the games left
  (0 when none are left), and its three top-ten tables lose the cleared games
  (and any entry naming a game with no statistics left in the file) and are
  topped up from the games left;
* ``Global Statistics.ini`` loses the same entries of the changed wheels from
  its last-played list and top-ten tables (topped up from the games left on
  every wheel), the changed wheels get their new totals in its wheel list, and
  a numeric ``Total_Global_Played_Time`` loses the cleared time.  Entries of
  wheels nothing was cleared from stay as they are.

Everything else in each file stays byte for byte: encoding, BOM, newlines,
blank lines and sections this module doesn't know.  RocketLauncher reads these
files at a launch and writes them back when the game exits, so callers must
not edit them while it runs.

Top-ten tables follow RocketLauncher's own ``Statistics.ahk``: ten slots, a
game listed only with a value above -3 (its "key missing" code), empty slots
written as ``N_Name=`` / ``N_Description=`` / ``N_Time_Played=-3``.
"""
from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Optional

from ._play_dates import possible_play_dates
from ._text import decode_windows_text, read_windows_text_with_encoding
from ._utils import atomic_write_bytes
from .playtime import balanced_name, stat_files
from .recent import _parse_time

_SECTION_RE = re.compile(r"^\ufeff?\s*\[(.*)\]\s*$")
_LINE_RE = re.compile(r"[^\n]*\n|[^\n]+\Z")
_DISC_RE = re.compile(r"\s*\((?:disc|disk|cd)\s*\d+[^)]*\)", re.IGNORECASE)

_GAME_KEYS = frozenset({
    "number_of_times_played", "total_time_played", "average_time_played",
    "last_time_played", "last_played",
})
# Table section (casefolded) -> (value key written per slot, game field it ranks by)
_TOP_TEN = {
    "topten_time_played": ("Time_Played", "total_time_played"),
    "topten_times_played": ("Times_Played", "number_of_times_played"),
    "top_ten_average_time_played": ("Time_Played", "average_time_played"),
}
_SLOTS = 10
_MISSING = -3  # RIni's "key not found", which RocketLauncher stores in empty slots


# ─── selection ────────────────────────────────────────────────────────────────


class _Patterns:
    """Case-insensitive names with ``*`` / ``?`` wildcards; remembers which matched."""

    def __init__(self, patterns: Iterable[str]) -> None:
        self.patterns = [p.strip() for p in patterns if p and p.strip()]
        # Brackets are literal (game names use them); only * and ? are wildcards.
        self._compiled = [
            re.sub(r"[\[\]]", lambda m: "[" + m.group(0) + "]", p.casefold())
            for p in self.patterns
        ]
        self.hit: set[str] = set()

    def __bool__(self) -> bool:
        return bool(self.patterns)

    def matches(self, name: str) -> bool:
        forms = {name.strip().casefold(), _exact(name)}
        found = False
        for raw, pat in zip(self.patterns, self._compiled):
            if any(fnmatch.fnmatchcase(form, pat) for form in forms):
                self.hit.add(raw)
                found = True
        return found

    def unmatched(self) -> list[str]:
        return [p for p in self.patterns if p not in self.hit]


@dataclass
class StatsSelection:
    """What to clear.  Empty *systems* means every wheel, empty *games* every
    game; *keep_games* are never cleared."""

    systems: tuple = ()
    games: tuple = ()
    keep_games: tuple = ()


# ─── plan ─────────────────────────────────────────────────────────────────────


@dataclass
class ClearedGame:
    system: str
    game: str
    seconds: int


@dataclass
class FileChange:
    path: Path
    system: str  # "" for Global Statistics.ini
    old_bytes: bytes
    new_bytes: bytes
    cleared: list = field(default_factory=list)  # ClearedGame


@dataclass
class StatsClearPlan:
    changes: list = field(default_factory=list)  # FileChange, wheel files first, Global last
    kept: list = field(default_factory=list)  # (system, game) protected by keep_games
    unmatched_systems: list = field(default_factory=list)
    unmatched_games: list = field(default_factory=list)
    unmatched_keep: list = field(default_factory=list)
    skipped: list = field(default_factory=list)  # messages about files left alone

    @property
    def cleared(self) -> list:
        return [g for c in self.changes for g in c.cleared]

    @property
    def cleared_seconds(self) -> int:
        return sum(g.seconds for g in self.cleared)


# ─── ini blocks ───────────────────────────────────────────────────────────────


@dataclass
class _Block:
    name: Optional[str]  # None for text before the first section
    lines: list  # with line endings; header first when name is not None

    @property
    def key(self) -> str:
        return (self.name or "").strip().casefold()

    def values(self) -> dict:
        out: dict = {}
        for line in self.lines[1 if self.name is not None else 0:]:
            text = line.rstrip("\r\n")
            if "=" not in text or text.lstrip().startswith((";", "#")):
                continue
            k, v = text.split("=", 1)
            out.setdefault(k.strip().casefold(), v.strip())
        return out

    def content_end(self) -> int:
        """Index of the first of the block's trailing blank lines."""
        i = len(self.lines)
        floor = 1 if self.name is not None else 0
        while i > floor and not self.lines[i - 1].strip():
            i -= 1
        return i


def _split_blocks(text: str) -> list:
    blocks = [_Block(None, [])]
    for line in _LINE_RE.findall(text):
        m = _SECTION_RE.match(line.rstrip("\r\n"))
        if m:
            blocks.append(_Block(m.group(1), [line]))
        else:
            blocks[-1].lines.append(line)
    return blocks


def _is_game(block: _Block) -> bool:
    return block.name is not None and bool(_GAME_KEYS & set(block.values()))


def _num(raw: Optional[str]) -> int:
    """RocketLauncher's arithmetic: blank or text counts as 0."""
    try:
        return int(float((raw or "").strip()))
    except ValueError:
        return 0


def _clear_name(description: str) -> str:
    """RocketLauncher's top-ten ``Name``: the description before its first ``(``."""
    return description.split("(", 1)[0].strip()


def _exact(name: str) -> str:
    return balanced_name(name).casefold()


def _disc_free(name: str) -> str:
    """Identity across a multi-disc game's discs, as its top-ten entry names it."""
    return _DISC_RE.sub("", balanced_name(name)).strip().casefold()


def _replace_body(block: _Block, body: list, nl: str) -> None:
    header = block.lines[0] if block.lines[0].endswith("\n") else block.lines[0] + nl
    block.lines = [header] + [line + nl for line in body] + block.lines[block.content_end():]


def _set_key(block: _Block, key: str, value: str, nl: str) -> None:
    """Set *key* (case-insensitive) in place, or add it after the header."""
    for i, line in enumerate(block.lines[1:], 1):
        text = line.rstrip("\r\n")
        if "=" in text and text.split("=", 1)[0].strip().casefold() == key.casefold():
            ending = line[len(text):] or ""
            block.lines[i] = text.split("=", 1)[0] + "=" + value + ending
            return
    block.lines.insert(1, f"{key}={value}{nl}")
    if not block.lines[0].endswith("\n"):
        block.lines[0] += nl


def _join(blocks: list, ending: str) -> str:
    text = "".join(line for b in blocks for line in b.lines)
    return text.rstrip("\r\n \t") + ending


@dataclass
class _Entry:
    """One slot of a top-ten / last-played table."""

    system: str
    name: str
    description: str
    value: str
    existing: bool = True

    @property
    def rank(self) -> int:
        return _num(self.value)


def _read_entries(block: _Block, value_key: str) -> list:
    vals = block.values()
    out = []
    index = 1
    while any(f"{index}_{k}".casefold() in vals for k in ("Name", "Description", "System")):
        e = _Entry(
            system=vals.get(f"{index}_system", ""),
            name=vals.get(f"{index}_name", ""),
            description=vals.get(f"{index}_description", ""),
            value=vals.get(f"{index}_{value_key}".casefold(), ""),
        )
        # An empty slot, or one RocketLauncher filled with an RIni error code
        # (-2 "no such section", -3 "no such key") instead of a game.
        if not (_is_code(e.name) and _is_code(e.description)):
            out.append(e)
        index += 1
    return out


def _is_code(text: str) -> bool:
    return re.fullmatch(r"\s*(-\d+)?\s*", text or "") is not None


def _table_lines(entries: list, value_key: str, *, with_system: bool, empty_value: str) -> list:
    out = []
    for i in range(1, _SLOTS + 1):
        e = entries[i - 1] if i <= len(entries) else None
        if with_system:
            out.append(f"{i}_System={e.system if e else ''}")
        out.append(f"{i}_Name={e.name if e else ''}")
        out.append(f"{i}_Description={e.description if e else ''}")
        out.append(f"{i}_{value_key}={e.value if e else empty_value}")
    return out


def _top_up(kept: list, candidates: list) -> list:
    """*kept* (still valid) plus *candidates* above -3, best first, ten at most.
    Existing entries stay ahead of new ones on equal values."""
    listed = {(e.system.casefold(), _exact(e.description)) for e in kept}
    extra = [
        c for c in candidates
        if c.rank > _MISSING and (c.system.casefold(), _exact(c.description)) not in listed
    ]
    extra.sort(key=lambda e: -e.rank)
    merged = kept + extra
    merged.sort(key=lambda e: -e.rank)  # stable
    return merged[:_SLOTS]


# ─── planning ─────────────────────────────────────────────────────────────────


def _is_global_file(path: Path) -> bool:
    return path.stem.casefold() == "global statistics"


def _system_of(path: Path) -> str:
    """``Settings/<System>/Statistics.ini`` names its folder; the others their file."""
    if path.name.casefold() == "statistics.ini":
        return path.parent.name
    return path.stem


@dataclass
class _Wheel:
    path: Path
    system: str
    data: bytes
    encoding: str
    blocks: list
    ending: str
    nl: str


def _load(path: Path, system: str, skipped: list) -> Optional[_Wheel]:
    try:
        data = path.read_bytes()
        text, encoding = read_windows_text_with_encoding(path)
    except (OSError, UnicodeDecodeError) as exc:
        skipped.append(f"{path}: can't read it ({exc}); left alone.")
        return None
    if text.encode(encoding, errors="surrogateescape") != data:
        skipped.append(f"{path}: its text doesn't read back to the same bytes; left alone.")
        return None
    ending = re.search(r"[\r\n \t]*\Z", text).group(0)
    nl = "\r\n" if "\r\n" in text else "\n"
    return _Wheel(path, system, data, encoding, _split_blocks(text), ending, nl)


def _encode(wheel: _Wheel, text: str) -> bytes:
    return text.encode(wheel.encoding, errors="surrogateescape")


def _candidate(system: str, game: _Block, field_name: str) -> _Entry:
    """A game left on a wheel, as a top-ten entry ranked by *field_name*."""
    name = balanced_name(game.name)
    return _Entry(system, _clear_name(name), name, game.values().get(field_name, ""), existing=False)


class _Survivors:
    """Which table entries of the changed wheels still name a game with
    statistics.  Entries of wheels nothing was cleared from always stay."""

    def __init__(self) -> None:
        self.changed: set = set()
        self.left_exact: set = set()  # (system, game) left on a changed wheel
        self.left_disc_free: set = set()
        self.cleared_exact: set = set()

    def add(self, system: str, gone: list, staying: list) -> None:
        s = system.casefold()
        self.changed.add(s)
        self.left_exact |= {(s, _exact(b.name)) for b in staying}
        self.left_disc_free |= {(s, _disc_free(b.name)) for b in staying}
        self.cleared_exact |= {(s, _exact(b.name)) for b in gone}

    def gone(self, system: str, description: str) -> bool:
        s = system.strip().casefold()
        if s not in self.changed:
            return False
        if (s, _exact(description)) in self.left_exact:
            return False
        if (s, _exact(description)) in self.cleared_exact:
            return True
        # Neither: a stale entry, or a disc named otherwise.  It stays only while
        # some disc of that game has statistics.
        return (s, _disc_free(description)) not in self.left_disc_free


def plan_stats_clear(rl_dir: Path, selection: StatsSelection,
                     earlier: Optional[dict] = None) -> StatsClearPlan:
    """Work out every file change without writing anything.

    With *earlier* (the files as they were, ``{file_key(path): bytes}``) a
    selected game isn't cleared: it goes back to what it was there."""
    plan = StatsClearPlan()
    systems = _Patterns(selection.systems)
    games = _Patterns(selection.games)
    keep = _Patterns(selection.keep_games)

    files = sorted(stat_files(Path(rl_dir)), key=lambda p: str(p).casefold())
    left: list = []  # (system, game block) still there afterward, every wheel
    totals: dict = {}  # system -> total after the change
    changed_totals: dict = {}
    survivors = _Survivors()
    returning: set = set()  # (system, game) that goes back to what it was

    for path in files:
        if _is_global_file(path):
            continue
        system = _system_of(path)
        in_scope = systems.matches(system) if systems else True
        wheel = _load(path, system, plan.skipped)
        if wheel is None:
            continue
        if earlier is not None and earlier.get(file_key(path)) == wheel.data:
            in_scope = False
        game_blocks = [b for b in wheel.blocks if _is_game(b)]
        gone = []
        for b in game_blocks:
            if not in_scope:
                continue
            if keep and keep.matches(b.name):
                plan.kept.append((system, balanced_name(b.name)))
                continue
            if games and not games.matches(b.name):
                continue
            gone.append(b)
        gone_ids = {id(b) for b in gone}
        staying = [b for b in game_blocks if id(b) not in gone_ids]
        back = _games_in((earlier or {}).get(file_key(path)))
        back = {name: block for name, block in back.items() if name in {_exact(b.name) for b in gone}}
        for b in gone:
            block = back.get(_exact(b.name))
            if block is not None:
                block.lines = block.lines[:block.content_end()]
                if not block.lines[-1].endswith("\n"):  # it was the last one in its file
                    block.lines[-1] += wheel.nl
                block.lines += b.lines[b.content_end():]
        left.extend((system, b) for b in [*staying, *back.values()])
        general = next((b for b in wheel.blocks if b.key == "general"), None)
        if not gone:
            totals[system] = _num(general.values().get("system_total_played_time")) if general else 0
            continue

        cleared = [ClearedGame(system, balanced_name(b.name), _seconds(b) - _seconds(back.get(_exact(b.name))))
                   for b in gone]
        old_total = general.values().get("system_total_played_time", "") if general else ""
        if earlier is not None and re.fullmatch(r"\d+", old_total):
            new_total = max(0, int(old_total) - sum(c.seconds for c in cleared))
        else:
            new_total = sum(_seconds(b) for b in [*staying, *back.values()])
        totals[system] = changed_totals[system] = new_total
        # Not the games that go back: the tables hold their newer values.
        survivors.add(system, gone, staying)
        returning |= {(system.casefold(), name) for name in back}

        blocks = [back.get(_exact(b.name)) if id(b) in gone_ids else b for b in wheel.blocks]
        blocks = [b for b in blocks if b is not None]
        if general is not None:
            _set_key(general, "System_Total_Played_Time", str(new_total), wheel.nl)
        for b in blocks:
            spec = _TOP_TEN.get(b.key)
            if spec is None:
                continue
            value_key, field_name = spec
            kept_entries = [
                e for e in _read_entries(b, value_key)
                if not survivors.gone(system, e.description)
            ]
            for e in kept_entries:
                e.system = system
            candidates = [_candidate(system, g, field_name) for g in [*staying, *back.values()]]
            _replace_body(b, _table_lines(_top_up(kept_entries, candidates), value_key,
                                          with_system=False, empty_value=str(_MISSING)), wheel.nl)
        new_bytes = _encode(wheel, _join(blocks, wheel.ending))
        plan.changes.append(FileChange(
            path=path, system=system, old_bytes=wheel.data, new_bytes=new_bytes,
            cleared=cleared,
        ))

    plan.unmatched_systems = systems.unmatched()
    plan.unmatched_games = games.unmatched()
    plan.unmatched_keep = keep.unmatched()

    if plan.changes:
        for path in files:
            if _is_global_file(path):
                change = _plan_global(path, plan, left, totals, changed_totals, survivors.gone,
                                      returning, earlier)
                if change is not None:
                    plan.changes.append(change)
    return plan


def _plan_global(path: Path, plan: StatsClearPlan, left: list, totals: dict,
                 changed_totals: dict, gone: Callable, returning: set,
                 earlier: Optional[dict]) -> Optional[FileChange]:
    wheel = _load(path, "", plan.skipped)
    if wheel is None or (earlier is not None and earlier.get(file_key(path)) == wheel.data):
        return None

    for b in wheel.blocks:
        if b.key == "general":
            raw = b.values().get("total_global_played_time", "")
            if re.fullmatch(r"-?\d+", raw or ""):
                _set_key(b, "Total_Global_Played_Time",
                         str(max(0, int(raw) - plan.cleared_seconds)), wheel.nl)
            elif earlier is not None:  # a launch that failed blanked it, as it does a wheel's total
                _set_key(b, "Total_Global_Played_Time", str(sum(totals.values())), wheel.nl)
        elif b.key == "last_played_games":
            _plan_last_played(b, left, gone, returning, wheel.nl)
        elif b.key == "topten_system_most_played":
            changed = {s.casefold(): t for s, t in changed_totals.items()}
            entries = []
            for e in _read_entries(b, "Time_Played"):
                new = changed.get(e.name.strip().casefold())
                if new is not None:
                    if new <= 0:
                        continue
                    e.value = str(new)
                entries.append(e)
            listed = {e.name.casefold() for e in entries}
            extra = sorted(
                (_Entry("", s, "", str(t), existing=False) for s, t in totals.items()
                 if t > 0 and s.casefold() not in listed),
                key=lambda e: -e.rank,
            )
            merged = entries + extra
            merged.sort(key=lambda e: -e.rank)
            body = []
            for i in range(1, _SLOTS + 1):
                e = merged[i - 1] if i <= len(merged) else None
                body += [f"{i}_Name={e.name if e else ''}", f"{i}_Time_Played={e.value if e else ''}"]
            _replace_body(b, body, wheel.nl)
        elif b.key in _TOP_TEN:
            value_key, field_name = _TOP_TEN[b.key]
            kept_entries = [e for e in _read_entries(b, value_key) if not gone(e.system, e.description)]
            candidates = [_candidate(system, g, field_name) for system, g in left]
            _replace_body(b, _table_lines(_top_up(kept_entries, candidates), value_key,
                                          with_system=True, empty_value=str(_MISSING)), wheel.nl)

    new_bytes = _encode(wheel, _join(wheel.blocks, wheel.ending))
    if new_bytes == wheel.data:
        return None
    return FileChange(path=path, system="", old_bytes=wheel.data, new_bytes=new_bytes)


def _plan_last_played(block: _Block, left: list, gone: Callable, returning: set, nl: str) -> None:
    """Drop cleared games' launches; fill the free slots with older launches of
    games that are left, newest first, so the list stays in date order. The
    launch a *returning* game had before goes back among the others."""
    kept = [e for e in _read_entries(block, "Date") if not gone(e.system, e.description)]
    dates = [_parse_time(e.value) for e in kept if e.value]
    oldest: Optional[datetime] = min((d for d in dates if d), default=None)
    if kept and (oldest is None or None in dates):
        extra: list = []  # dates we can't read: don't guess an order
    else:
        listed = {(e.system.casefold(), _exact(e.description)) for e in kept}
        extra = []
        for system, g in left:
            raw = g.values().get("last_time_played") or g.values().get("last_played") or ""
            when = _parse_time(raw) if raw else None
            if when is None:
                continue
            if oldest is not None and when >= oldest and (system.casefold(), _exact(g.name)) not in returning:
                continue
            if (system.casefold(), _exact(g.name)) in listed:
                continue
            entry = _candidate(system, g, "last_time_played")
            entry.value = raw
            extra.append((when, entry))
    rows = [(_parse_time(e.value), e) for e in kept]
    for when, entry in sorted(extra, key=lambda pair: pair[0], reverse=True):
        # Put in, not sorted in: without an AM/PM sign the list's own order is surer than its dates.
        place = next((i for i, (other, _e) in enumerate(rows) if other and other < when), len(rows))
        rows.insert(place, (when, entry))
    rows = [e for _, e in rows[:_SLOTS]]
    body = []
    for i in range(1, _SLOTS + 1):
        e = rows[i - 1] if i <= len(rows) else None
        body += [
            f"{i}_System={e.system if e else ''}",
            f"{i}_Name={e.name if e else ''}",
            f"{i}_Description={e.description if e else ''}",
            f"{i}_Date={e.value if e else ''}",
        ]
    _replace_body(block, body, nl)


# ─── taking back one launch ───────────────────────────────────────────────────

# Seconds after a launch in which its play can begin, unless the run waited longer.
_LAUNCH_WINDOW = 300


def file_key(path) -> str:
    return os.path.normcase(str(path))


def read_stats(rl_dir: Path) -> dict:
    """``{file_key(path): bytes}`` of every statistics file."""
    return {file_key(p): p.read_bytes() for p in stat_files(Path(rl_dir))}


def _games_in(data: Optional[bytes]) -> dict:
    """``{game: its block}`` of a statistics file's content."""
    if not data:
        return {}
    return {_exact(b.name): b for b in _split_blocks(decode_windows_text(data)[0]) if _is_game(b)}


def _seconds(block: Optional[_Block]) -> int:
    return _num(block.values().get("total_time_played")) if block else 0


def _parts(data: bytes) -> set:
    """What RocketLauncher never takes out of a statistics file: its sections
    and each game's values. ``ValueError`` when it isn't text."""
    text = decode_windows_text(data)[0]
    if "\0" in text:
        raise ValueError("zero bytes")
    parts: set = set()
    for b in _split_blocks(text):
        if b.name is not None:
            parts.add((_exact(b.name), ""))
            if _is_game(b):
                parts |= {(_exact(b.name), key) for key in b.values()}
    return parts


def damaged_since(paths: Iterable[Path], before: dict) -> list:
    """The files among *paths* that lack something they had in *before*
    (:func:`read_stats`): a power cut leaves them empty, full of zero bytes, or
    cut short."""
    damaged = []
    for path in paths:
        try:
            had = _parts(before[file_key(path)])
        except ValueError:
            continue        # damaged already then
        try:
            whole = had <= _parts(path.read_bytes())
        except (FileNotFoundError, ValueError):
            whole = False
        if not whole:
            damaged.append(path)
    return damaged


def _is_that_play(path: Path, before: Optional[_Block], now: Optional[_Block],
                  launched: float, start_by: float) -> bool:
    """Whether *now* is *before* plus one play, and that play is the one of the
    game launched at *launched*, which had until *start_by* to open."""
    if now is None:
        return False
    values = now.values()
    # A game's first play is saved as -1 in Data/Statistics (playtime.RL_STORED_COUNT_OFFSET).
    unplayed = -2 if path.parent.name.casefold() == "statistics" else 0
    count = _num(before.values().get("number_of_times_played")) if before else unplayed
    if _num(values.get("number_of_times_played")) != count + 1:
        return False
    date = values.get("last_time_played") or values.get("last_played") or ""
    window = max(_LAUNCH_WINDOW, start_by - launched)
    # The date may be the play's start or its end.
    return any(-5 <= when.timestamp() - launched - played <= window
               for when in possible_play_dates(date) or filter(None, [_parse_time(date)])
               for played in (0, max(0, _seconds(now) - _seconds(before))))


def _listed_since(before: Optional[bytes], now: Optional[bytes]) -> set:
    """``{(system, game, date)}`` of the plays that ``Global Statistics.ini``
    lists as the last ones *now*, and didn't in *before*."""
    def listed(data: Optional[bytes]) -> set:
        return {(e.system.strip().casefold(), _exact(e.description or e.name), e.value.strip())
                for b in _split_blocks(decode_windows_text(data or b"")[0]) if b.key == "last_played_games"
                for e in _read_entries(b, "Date")}

    return listed(now) - listed(before)


def only_global_lists(rl_dir: Path, before: dict, system: str, game: str) -> bool:
    """Whether *game* was played since *before* by ``Global Statistics.ini``
    alone: its wheel's file was damaged, and put back."""
    now = read_stats(rl_dir)
    return any((s, g) == (system.casefold(), _exact(game)) for key, data in now.items() if _is_global_file(Path(key))
               for s, g, _date in _listed_since(before.get(key), data))


ONLY_THE_LAUNCH = "only the launch"     # nothing else was played
WITH_OTHERS = "with others"             # the launch was saved, and so were later plays
NOT_FOUND = "not found"                 # later plays only: no sign of the launch
UNCLEAR = "unclear"


def what_was_played(rl_dir: Path, before: dict, system: str, game: str,
                    launched: float, start_by: float) -> str:
    """What was saved since *before* (:func:`read_stats`), when *game* of
    *system* was launched at *launched* and had until *start_by* to open: one
    of the constants above."""
    now = read_stats(rl_dir)
    changed: set = set()
    found = []
    recent: set = set()
    try:
        for key in set(before) | set(now):
            path = Path(key)
            if before.get(key) == now.get(key):
                continue
            if _is_global_file(path):
                recent |= _listed_since(before.get(key), now.get(key))
                continue
            old, new = _games_in(before.get(key)), _games_in(now.get(key))
            for name in set(old) | set(new):
                a, b = old.get(name), new.get(name)
                if a and b and a.values() == b.values():
                    continue
                if (_system_of(path).casefold(), name) == (system.casefold(), _exact(game)):
                    found.append(_is_that_play(path, a, b, launched, start_by))
                else:
                    changed.add((key, name))
    except UnicodeDecodeError:
        return UNCLEAR
    if not all(found):
        return UNCLEAR
    # Plays that only this list still has, as a power cut took them from their wheel's file.
    until = launched + max(_LAUNCH_WINDOW, start_by - launched)
    changed |= {(s, g) for s, g, date in recent if (s, g) != (system.casefold(), _exact(game))
                or not (found or any(launched - 5 <= when.timestamp() <= until
                                     for when in possible_play_dates(date) or filter(None, [_parse_time(date)])))}
    if not changed:
        return ONLY_THE_LAUNCH
    return WITH_OTHERS if found else NOT_FOUND


# ─── applying ─────────────────────────────────────────────────────────────────


def changed_since_plan(plan: StatsClearPlan) -> list:
    """Files whose bytes differ from what the plan read (a game was played since)."""
    out = []
    for c in plan.changes:
        try:
            if c.path.read_bytes() != c.old_bytes:
                out.append(c.path)
        except OSError:
            out.append(c.path)
    return out


def apply_stats_clear(plan: StatsClearPlan) -> list:
    """Write every planned file; returns error messages (empty on success).
    Writes nothing when any file changed since the plan was made."""
    moved = changed_since_plan(plan)
    if moved:
        return [f"{p} changed since it was read; nothing was written. Run it again." for p in moved]
    errors = []
    for c in plan.changes:
        try:
            atomic_write_bytes(c.path, c.new_bytes)
        except OSError as exc:
            errors.append(f"{c.path}: {exc}")
    return errors


def rocketlauncher_running() -> bool:
    """True while RocketLauncher runs a game: it writes its statistics back
    when the game exits, which would undo an edit made meanwhile."""
    try:
        from . import _win32

        procs = _win32.list_processes()
    except Exception:  # noqa: BLE001 - not Windows, or the API is unavailable
        return False
    names = {"rocketlauncher.exe", "rocketlaunchergame.exe"}
    return any((p.name or "").lower() in names for p in procs)
