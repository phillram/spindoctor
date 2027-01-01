"""Region/version curation — pick the best ROM per game and retire the rest.

Where ``find-dupes`` only reports collisions, ``curate`` actively chooses a
preferred variant per normalized title and groups the losers as candidates for
archiving or deletion.

Files are versions of one game when their names match without their tags. The
disks, sides and tracks of a game are not: "(Disk 2)" is only compared with the
"(Disk 2)" of another region or revision.

Selection rules (priority order):

  1. Exclude prototypes/demos/betas (unless ``prefer_no_proto=False``).
  2. Pick the highest-priority region — the first region in *preferences*
     that any candidate matches. ``"World"`` and untagged ROMs are treated
     as wildcards when scoring against the preferences list.
  3. Within the preferred region, prefer the highest revision label
     (``"Rev 2"`` > ``"Rev 1"`` > ``"Rev B"`` > no revision), then the highest version
     (``"v1.10"`` > ``"v1.2"`` > no version). Pass ``prefer_revision_latest=False``
     to invert this.
  4. Tiebreak by lexicographic filename for determinism.

Apply / undo mirrors :mod:`spindoctor.misplaced` and :mod:`spindoctor.migrate`:
each ``apply_curation`` writes a JSON manifest under
``~/.spindoctor/curation/`` so the action can be reversed in one command.
"""
from __future__ import annotations

import json
import re
import shutil
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from ._utils import move_no_replace, numbered_path_key, unique_path
from ._undo import begin_step, complete_step, finish_undo, undo_entries
from typing import Iterable, Optional

from .audit import disc_parts_among, find_system_roms, keeps_title_case
from .config import CONFIG_DIR, Config
from .discs import sheet_parts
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


# ─── data classes ─────────────────────────────────────────────────────────────


@dataclass
class CurationGroup:
    """One normalized title with multiple variants — keep one, retire the rest."""
    title: str
    keep: Path
    retire: list[Path] = field(default_factory=list)
    reasons: dict[str, str] = field(default_factory=dict)


# ─── selection scoring ────────────────────────────────────────────────────────


def _is_prototype(info: dict) -> bool:
    """Return True if a tag in the file name marks this ROM as proto-class.

    Only tags count, not the title: "Demon's Crest" and "Street Fighter Alpha"
    are finished games.
    """
    return any(_PROTO_WORD.search(tag) for tag in _TAG.findall(info.get("base") or ""))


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


def _score(info: dict, preferences: list[str], prefer_revision_latest: bool) -> tuple:
    """Lower score wins. Composite of region, revision and version rank, filename."""
    region = _region_rank(info.get("regions") or [], preferences)
    revision = _revision_rank(info.get("revision"))
    version = _version_rank(info.get("version"))
    if prefer_revision_latest:  # the lowest score wins, so the newest has to be lowest
        revision = tuple(-n for n in revision)
        version = tuple(-n for n in version)
    return (region, revision, version, (info.get("base") or "").lower())


def _explain(info: dict, preferences: list[str]) -> str:
    """One-line human-readable reason describing why this ROM placed where it did."""
    regions = info.get("regions") or []
    rev = info.get("revision")
    parts: list[str] = []
    if regions:
        parts.append(f"region={','.join(regions)}")
    else:
        parts.append("region=untagged")
    if rev:
        parts.append(f"rev={rev}")
    if info.get("version"):
        parts.append(f"v{info['version']}")
    rank = _region_rank(regions, preferences)
    if rank < len(preferences):
        parts.append(f"matches '{preferences[rank]}'")
    return "; ".join(parts)


# ─── curation ─────────────────────────────────────────────────────────────────


def curate_system(
    system_name: str,
    config: Config,
    preferences: Optional[list[str]] = None,
    prefer_revision_latest: bool = True,
    prefer_no_proto: bool = True,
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
    prefs = preferences if preferences is not None else list(DEFAULT_REGION_PREFERENCES)
    # Where RocketLauncher looks (its Rom_Path and Rom_Extension), as audit does.
    # A game kept in its own subfolder (<name>\\<name>.cue) is left alone: moving
    # the one file would strand the rest of the folder.
    roms = {key: info for key, info in find_system_roms(system_name, config).roms.items()
            if info.path.parent.name.lower() != info.name.lower()}
    # Tracks and discs a sheet or playlist names are parts of that game, not
    # versions of their own (see spindoctor.audit.disc_parts_among).
    parts = disc_parts_among([info.path for info in roms.values()])
    roms = {key: info for key, info in roms.items() if info.path not in parts}
    if not roms:
        return []

    # Bucket ROM paths by normalized title, alongside parsed variant info.
    groups: dict[tuple[str, str], list[tuple[Path, dict]]] = defaultdict(list)
    for info in roms.values():
        parsed = parse_variant(info.path.stem)
        title = normalize(info.path.stem)
        if not title:
            continue
        groups[title, piece_of_game(info.path.stem)].append((info.path, parsed))

    out: list[CurationGroup] = []
    for (title, piece), members in groups.items():
        if len(members) < 2:
            continue

        # Filter prototypes if requested. If filtering wipes everything we
        # fall back to the unfiltered list so the user still gets a choice.
        if prefer_no_proto:
            non_proto = [(p, v) for (p, v) in members if not _is_prototype(v)]
            if non_proto:
                pool = non_proto
            else:
                pool = members
        else:
            pool = members

        # Pick winner
        ranked = sorted(
            pool,
            key=lambda pv: _score(pv[1], prefs, prefer_revision_latest),
        )
        keep_path, keep_info = ranked[0]
        retire = [p for (p, _v) in members if p != keep_path]

        reasons: dict[str, str] = {
            keep_path.name: f"keep — {_explain(keep_info, prefs)}",
        }
        for path, info in members:
            if path == keep_path:
                continue
            note = _explain(info, prefs)
            if prefer_no_proto and _is_prototype(info):
                note = f"prototype/demo/beta; {note}"
            reasons[path.name] = f"retire — {note}"
        # A disc game goes with its tracks (an .m3u with its discs), unless the
        # kept game uses the same file.
        kept_parts = set(sheet_parts(keep_path))
        for sheet in list(retire):
            for part in sheet_parts(sheet):
                if part not in retire and part != keep_path and part not in kept_parts:
                    retire.append(part)
                    reasons[part.name] = f"retire — part of {sheet.name}"

        out.append(CurationGroup(
            title=f"{title} ({piece})" if piece else title,
            keep=keep_path,
            retire=sorted(retire, key=lambda p: p.name.lower()),
            reasons=reasons,
        ))

    out.sort(key=lambda g: g.title)
    return out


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
            for path in group.retire:
                if not path.exists():
                    result.skipped.append((path, "source missing"))
                    continue
                if action == "delete":
                    try:
                        path.unlink()
                        result.deleted.append(path)
                    except OSError as e:
                        result.skipped.append((path, f"delete failed: {e}"))
                    continue

                # archive, beside the file: a ROM folder RocketLauncher uses may
                # be anywhere (another drive), not under roms_dir
                dest = path.parent / RETIRED_SUBFOLDER / path.name
                if dest.exists():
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


def undo_curation(manifest_path: Path) -> dict:
    """Reverse the archive moves recorded in *manifest_path*.

    Delete-action manifests are not produced by :func:`apply_curation`, so
    the only thing this needs to handle is the archive case.
    """
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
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
