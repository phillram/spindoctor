"""RocketLauncher losing play times: the fix for its script, and the repair.

``Lib\\Statistics.ahk`` saves a play when RocketLauncher exits, also when the
launch failed before the play timer started.  The time played is then blank,
and in AutoHotkey a number plus a blank is a blank: the game's saved total, its
wheel's and the overall one are all wiped, and adding to a blank keeps them
blank from then on.  One failed launch erases a game's whole play time.

:func:`fix_script` changes that script so a failed launch saves nothing and a
blank total counts as 0.  It only knows the script of RocketLauncher 1.2
(:data:`_STOCK_SHA256`); any other version is left alone.  Play counts are
still saved two low, which :func:`spindoctor.playtime.real_play_count` and
RocketLauncher's older statistics rely on.

:func:`plan` finds the totals already lost.  A game's lost time can't be
brought back, so it becomes 0; a wheel's total becomes the sum of its games.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime
from pathlib import Path
from typing import NamedTuple, Optional

from ._undo import checkpoint, read_record
from ._utils import atomic_write_bytes, unique_path
from .config import CONFIG_DIR
from .statsclear import _is_game, _num, _set_key, _split_blocks

BACKUPS_DIR = CONFIG_DIR / "play-times"
RECORD = "undo.json"        # beside the originals, in the backup folder of a fix
GLOBAL_FILE = "Global Statistics.ini"

# ─── the script ───────────────────────────────────────────────────────────────

# Statistics.ahk 1.0.5 with LF newlines.
_STOCK_SHA256 = "079ac40e7247ad2faf6eed10b8323acebeab5630bc3f4852d7d055e051c2e091"
_LABEL = "UpdateStatistics:\n"
_SKIP_FAILED = """\
    ; A launch that failed never started the play timer: record nothing for it.
    if !gameSectionStartTime
    {   RLLog.Info(A_ThisLabel . " - Game never started, statistics not updated.")
        return
    }
"""
_UPDATING = "    ;Updating final statistics values\n"
_BLANK_IS_ZERO = """\
    ; A blank or negative saved time counts as 0. The play count keeps its -2 start, which other
    ; programs allow for (Statistic_1); Statistic_2 is a date.
    loop, 6 {
        if (a_index = 2)
            continue
        lowestStatistic := (a_index = 1) ? -2 : 0
        if (Initial_General_Statistics_Statistic_%a_index% = "" || Initial_General_Statistics_Statistic_%a_index% < lowestStatistic)
            Initial_General_Statistics_Statistic_%a_index% := lowestStatistic
    }
"""

FIXED = "fixed"
NEEDS_FIX = "needs fix"
UNKNOWN = "unknown"     # another version, or edited: never touched
MISSING = "missing"


def script_path(rocketlauncher_dir) -> Path:
    return Path(rocketlauncher_dir) / "Lib" / "Statistics.ahk"


def statistics_dir(rocketlauncher_dir) -> Path:
    return Path(rocketlauncher_dir) / "Data" / "Statistics"


def script_state(data: bytes) -> str:
    text = data.decode("latin-1").replace("\r\n", "\n")
    if _SKIP_FAILED in text and _BLANK_IS_ZERO in text:
        return FIXED
    if hashlib.sha256(text.encode("latin-1")).hexdigest() == _STOCK_SHA256:
        return NEEDS_FIX
    return UNKNOWN


def fix_script(data: bytes) -> bytes:
    """The fixed script, for *data* whose :func:`script_state` is NEEDS_FIX."""
    text = data.decode("latin-1")
    newline = "\r\n" if "\r\n" in text else "\n"
    text = text.replace("\r\n", "\n")
    text = text.replace(_LABEL, _LABEL + _SKIP_FAILED, 1)
    text = text.replace(_UPDATING, _BLANK_IS_ZERO + _UPDATING, 1)
    return text.replace("\n", newline).encode("latin-1")


# ─── the statistics ───────────────────────────────────────────────────────────

# Two files run together: "Total_Time_Played=280[General]".
_RUN_IN_HEADER = re.compile(
    r"^\s*[^;#\[\s=][^=]*=.*\[(General|Last_Played_Games|Top_?Ten_\w+)\]\s*$", re.IGNORECASE)


class Change(NamedTuple):
    path: Path
    old: bytes
    new: bytes
    games: "list[str]"      # whose blank time becomes 0


class Plan(NamedTuple):
    script: str                     # FIXED, NEEDS_FIX, UNKNOWN or MISSING
    changes: "list[Change]"         # script first, then statistics files
    mixed_up: "list[Path]"          # parts of another file in it: left alone
    unreadable: "list[str]"

    @property
    def games(self) -> "list[str]":
        return [g for c in self.changes for g in c.games]

    @property
    def statistics(self) -> "list[Change]":
        return [c for c in self.changes if c.path.suffix.lower() == ".ini"]


def _blank(block, key: str) -> bool:
    return block.values().get(key.casefold()) == ""


def plan(rocketlauncher_dir, *, shortcut_wheels=()) -> Plan:
    """What :func:`apply` would write.  *shortcut_wheels* are left out of the
    overall total: their games were counted on their own wheels too."""
    changes: "list[Change]" = []
    mixed: "list[Path]" = []
    unreadable: "list[str]" = []

    script = script_path(rocketlauncher_dir)
    state = MISSING
    try:
        data = script.read_bytes()
    except FileNotFoundError:
        pass
    except OSError as exc:
        state = UNKNOWN
        unreadable.append(f"{script}: {exc}")
    else:
        state = script_state(data)
        if state == NEEDS_FIX:
            changes.append(Change(script, data, fix_script(data), []))

    skip = {name.lower() for name in shortcut_wheels}
    overall = 0
    global_file: Optional[Path] = None
    folder = statistics_dir(rocketlauncher_dir)
    for path in sorted(folder.glob("*.ini")) if folder.is_dir() else []:
        if path.name.lower() == GLOBAL_FILE.lower():
            global_file = path
            continue
        try:
            data = path.read_bytes()
        except OSError as exc:
            unreadable.append(f"{path}: {exc}")
            continue
        # latin-1 gives every byte back unchanged, and all the keys are ASCII.
        text = data.decode("latin-1")
        if any(_RUN_IN_HEADER.match(line) for line in text.splitlines()):
            mixed.append(path)
            continue
        blocks = _split_blocks(text)
        games = [b for b in blocks if _is_game(b)]
        lost = [b for b in games if _blank(b, "Total_Time_Played")]
        for b in lost:
            _set_key(b, "Total_Time_Played", "0", "\r\n")
        total = sum(max(0, _num(b.values().get("total_time_played"))) for b in games)
        for b in blocks:
            if b.key == "general":
                if _blank(b, "System_Total_Played_Time"):
                    _set_key(b, "System_Total_Played_Time", str(total), "\r\n")
                total = max(0, _num(b.values().get("system_total_played_time"))) or total
                break
        if path.stem.lower() not in skip:
            overall += total
        new = "".join(line for b in blocks for line in b.lines).encode("latin-1")
        if new != data:
            changes.append(Change(path, data, new, [f"{b.name} ({path.stem})" for b in lost]))

    # With a file left out, the sum would be too low.
    if global_file is not None and not mixed and not unreadable:
        try:
            data = global_file.read_bytes()
        except OSError as exc:
            unreadable.append(f"{global_file}: {exc}")
        else:
            text = data.decode("latin-1")
            if any(_RUN_IN_HEADER.match(line) for line in text.splitlines()):
                mixed.append(global_file)
            else:
                blocks = _split_blocks(text)
                for b in blocks:
                    if b.key == "general" and _blank(b, "Total_Global_Played_Time"):
                        _set_key(b, "Total_Global_Played_Time", str(overall), "\r\n")
                        new = "".join(line for x in blocks for line in x.lines).encode("latin-1")
                        changes.append(Change(global_file, data, new, []))
                        break
    return Plan(state, changes, mixed, unreadable)


def apply(planned: Plan) -> Path:
    """Copy every file to a new backup folder, then write the changes; returns
    that folder, which :func:`undo` can put back.  Raises ``OSError``, before
    anything is written when a file changed since *planned* was made or can't
    be backed up."""
    for c in planned.changes:
        if c.path.read_bytes() != c.old:
            raise OSError(f"{c.path} changed since it was read. Run it again.")
    now = datetime.now()
    folder = unique_path(BACKUPS_DIR / now.strftime("%Y-%m-%d_%H%M%S"))
    folder.mkdir(parents=True)
    for c in planned.changes:
        atomic_write_bytes(folder / c.path.name, c.old)
    checkpoint(folder / RECORD, {"timestamp": now.strftime("%Y%m%d_%H%M%S"), "files": [
        {"path": str(c.path), "backup": str(folder / c.path.name), "written": hashlib.sha256(c.new).hexdigest()}
        for c in planned.changes]})
    for c in planned.changes:
        atomic_write_bytes(c.path, c.new)
    return folder


# ─── undo ─────────────────────────────────────────────────────────────────────

_PUT_BACK, _IS_BACK, _CHANGED, _GONE = "put back", "is back", "changed", "gone"


def list_records() -> "list[Path]":
    """The records of the fixes, oldest first, also of those undone already."""
    return sorted(BACKUPS_DIR.glob(f"*/{RECORD}")) if BACKUPS_DIR.is_dir() else []


def latest_record() -> Optional[Path]:
    """The newest fix that isn't undone yet."""
    for path in reversed(list_records()):
        try:
            if all(e.get("undone") for e in read_record(path, "files", ("path", "backup"))["files"]):
                continue
        except (OSError, ValueError, KeyError):
            pass            # the undo says what is wrong with it
        return path
    return None


def _state(entry: dict) -> str:
    try:
        now = Path(entry["path"]).read_bytes()
        if now == Path(entry["backup"]).read_bytes():
            return _IS_BACK
    except OSError:
        return _GONE
    return _PUT_BACK if hashlib.sha256(now).hexdigest() == entry.get("written") else _CHANGED


def undo_steps(data: dict) -> "list[str]":
    """What undoing the record *data* does, a line for each file."""
    says = {_PUT_BACK: "Put back {}", _CHANGED: "Stays, because a game was played or it was changed since: {}",
            _GONE: "Can't come back, because it or its copy isn't there: {}"}
    found = [(_state(entry), entry["path"]) for entry in data.get("files") or () if not entry.get("undone")]
    return [says[state].format(path) for state, path in found if state in says]


def undo(record: Path) -> dict:
    """Put back the files the fix of *record* changed.  One changed since, by a
    game that was played or by hand, stays, and can't be undone later either."""
    data = read_record(record, "files", ("path", "backup"))
    summary: dict = {"restored": 0, "kept": [], "errors": []}
    for entry in data["files"]:
        if entry.get("undone"):
            continue
        state = _state(entry)
        if state == _GONE:
            summary["errors"].append(f"{entry['path']} or its copy {entry['backup']} isn't there")
            continue
        if state == _CHANGED:
            summary["kept"].append(entry["path"])
        elif state == _PUT_BACK:
            try:
                atomic_write_bytes(Path(entry["path"]), Path(entry["backup"]).read_bytes())
            except OSError as exc:
                summary["errors"].append(f"{entry['path']}: {exc}")
                continue
            summary["restored"] += 1
        entry["undone"] = True
    try:
        checkpoint(record, data)
    except OSError as exc:
        summary["errors"].append(f"Could not save that this was undone: {exc}")
    return summary
