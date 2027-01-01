"""ROM integrity verification against No-Intro / Redump DAT files.

A *DAT* file is the standard XML manifest format published by No-Intro,
Redump, and TOSEC that lists known-good ROMs along with their CRC32,
MD5, and SHA1 hashes. This module reads a DAT and verifies that every
ROM file in a system folder either:

* matches a known entry exactly (good)
* has a hash collision with a different name (renamed copy)
* is unknown to the DAT (homebrew, hack, bad dump)

DAT format (simplified)::

    <datafile>
      <header><name>...</name></header>
      <game name="Title">
        <rom name="Title.nes" size="262144" crc="abcd1234"
             md5="..." sha1="..."/>
      </game>
    </datafile>

MAME's DATs name the same element ``<machine>``.

The verifier reads the DAT's ``rom`` entries and matches by SHA1 first,
then CRC32, then size+name as a fallback. Hashing is done lazily — no
per-file SHA1 unless the size already matched something in the DAT.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Literal, Optional

from . import archives
from ._utils import hash_stream


MatchMode = Literal["inner", "wrapper", "auto"]

# No-Intro, Redump, TOSEC and old MAME DATs use <game>; MAME's use <machine>.
_GAME_TAGS = ("game", "machine")


@dataclass(frozen=True)
class DatEntry:
    game_name: str
    rom_name: str
    size: int
    crc: Optional[str]
    sha1: Optional[str]
    clone_of: str = ""


@dataclass
class VerifyEntry:
    path: Path
    status: str          # "good" | "renamed" | "bad" | "unknown"
    expected_name: Optional[str] = None
    detail: str = ""


@dataclass
class VerifyReport:
    system: str
    dat_path: Path
    entries: list[VerifyEntry] = field(default_factory=list)
    summary: dict[str, int] = field(default_factory=dict)


def parse_dat(dat_path: Path) -> list[DatEntry]:
    """Parse a No-Intro / Redump DAT file into a list of ``DatEntry``.

    Tolerant of missing hashes — a real-world DAT may carry only CRC for
    older systems or only SHA1 for Redump CD images.

    Raises ValueError, worded for the user, when the file isn't an XML DAT.
    """
    try:
        root = ET.parse(dat_path).getroot()
    except ET.ParseError as e:
        raise ValueError(
            f"{dat_path.name} isn't an XML DAT file ({e}). Text DATs "
            f"(ClrMamePro format) aren't supported; download the XML version."
        ) from e
    entries: list[DatEntry] = []
    for game in root.iter():
        if game.tag not in _GAME_TAGS:
            continue
        game_name = game.get("name", "")
        for rom in game.iter("rom"):
            try:
                size = int(rom.get("size", "0") or "0")
            except ValueError:
                size = 0
            entries.append(DatEntry(
                game_name=game_name,
                rom_name=rom.get("name", ""),
                size=size,
                crc=(rom.get("crc") or "").lower() or None,
                sha1=(rom.get("sha1") or "").lower() or None,
                clone_of=game.get("cloneof", ""),
            ))
    if not entries and root.tag != "datafile":
        raise ValueError(f"{dat_path.name} doesn't list any ROMs, so it isn't a DAT file.")
    return entries


def _index(entries: Iterable[DatEntry]) -> dict[str, dict]:
    """Group entries by lookup key for fast hash matching."""
    by_sha1: dict[str, list[DatEntry]] = {}
    by_crc: dict[str, list[DatEntry]] = {}
    by_size: dict[int, list[DatEntry]] = {}
    by_name: dict[str, DatEntry] = {}
    by_game: dict[str, dict[str, DatEntry]] = {}
    clones: dict[str, set[str]] = {}
    for e in entries:
        if e.sha1:
            by_sha1.setdefault(e.sha1, []).append(e)
        if e.crc:
            by_crc.setdefault(e.crc, []).append(e)
        if e.size:
            by_size.setdefault(e.size, []).append(e)
        if e.rom_name:
            by_name[e.rom_name.lower()] = e
            by_game.setdefault(e.game_name.lower(), {})[e.rom_name.lower()] = e
        if e.clone_of:
            clones.setdefault(e.clone_of.lower(), set()).add(e.game_name.lower())
    return {"sha1": by_sha1, "crc": by_crc, "size": by_size, "name": by_name,
            "game": by_game, "clones": clones}


def _hash_file(path: Path, want_sha1: bool, want_crc: bool) -> tuple[Optional[str], Optional[str]]:
    try:
        with open(path, "rb") as f:
            sha1, crc, _ = hash_stream(f, want_sha1=want_sha1, want_crc=want_crc)
    except OSError:
        return None, None
    return sha1, crc


def _classify_by_wrapper_hash(path: Path, index: dict[str, dict]) -> VerifyEntry:
    """Hash the file's bytes directly and classify against ``index``.

    This is the size→sha1/crc fallback path also used for non-archive ROMs.
    Some DATs (TOSEC, older sets) catalog wrapper-byte hashes rather than
    inner-content hashes, so this is the right matcher for them even when
    the file happens to be a ``.zip``.
    """
    try:
        size = path.stat().st_size
    except OSError as e:
        return VerifyEntry(path=path, status="unknown", detail=f"stat failed: {e}")

    candidates = index["size"].get(size, [])
    if not candidates:
        named = index["name"].get(path.name.lower())
        if named:
            return VerifyEntry(
                path=path, status="bad",
                expected_name=named.rom_name,
                detail=f"name match but size {size} ≠ {named.size}",
            )
        return VerifyEntry(path=path, status="unknown", detail=f"size {size} not in DAT")

    want_sha1 = any(c.sha1 for c in candidates)
    want_crc = any(c.crc for c in candidates)
    sha1_hex, crc_hex = _hash_file(path, want_sha1, want_crc) if want_sha1 or want_crc else (None, None)

    for kind, digest in (("sha1", sha1_hex), ("crc", crc_hex)):
        aliases = index[kind].get(digest, []) if digest else []
        if not aliases:
            continue
        match = next(
            (e for e in aliases if e.rom_name.lower() == path.name.lower()),
            aliases[0],
        )
        if path.name.lower() == match.rom_name.lower():
            return VerifyEntry(path=path, status="good", expected_name=match.rom_name)
        return VerifyEntry(
            path=path, status="renamed", expected_name=match.rom_name,
            detail=f"{kind} match — DAT calls it '{match.rom_name}'",
        )

    named = next((e for e in candidates if e.rom_name.lower() == path.name.lower()
                  and not e.sha1 and not e.crc), None)
    if named is not None:
        return VerifyEntry(
            path=path, status="good", expected_name=named.rom_name,
            detail="size and name match (DAT has no supported hash; content not verified)",
        )
    if not want_sha1 and not want_crc:
        return VerifyEntry(path=path, status="unknown", detail="DAT has no supported hash for this size")

    expected = candidates[0]
    return VerifyEntry(
        path=path, status="bad",
        expected_name=expected.rom_name,
        detail=f"size matches '{expected.rom_name}' but hash differs",
    )


def _classify_archive(
    path: Path,
    index: dict[str, dict],
    match_mode: MatchMode = "auto",
) -> VerifyEntry:
    """Verify an archive by hashing its inner contents instead of the wrapper.

    For multi-entry archives (zip/7z/rar) any inner SHA1 hit promotes the file
    to ``good`` (or ``renamed`` if the inner filename differs from the DAT
    entry), unless another file in it has the name of one of the set's ROMs
    but not its hash: then it's ``bad``. CHDs carry a single ``rawsha1`` in
    their header that DATs match against directly. Missing optional
    dependencies degrade to ``unknown`` with a one-line install hint.

    When ``match_mode`` is ``"auto"`` and inner-content matching turns up
    nothing, this falls back to wrapper-byte hashing (used by TOSEC-style
    DATs). When ``match_mode`` is ``"wrapper"``, the archive is never opened
    — we just hash the file directly. When ``match_mode`` is ``"inner"``,
    only inner-content matching is attempted.
    """
    if match_mode == "wrapper":
        return _classify_by_wrapper_hash(path, index)

    inner_result = _classify_archive_inner(path, index)
    if match_mode == "inner":
        return inner_result
    if inner_result.status != "unknown":
        return inner_result

    # auto mode: inner returned nothing — try wrapper hashing as a fallback for
    # TOSEC-style DATs that catalog the archive bytes directly.
    wrapper_result = _classify_by_wrapper_hash(path, index)
    if wrapper_result.status == "unknown":
        return inner_result
    suffix = " (wrapper match)"
    detail = f"{wrapper_result.detail}{suffix}" if wrapper_result.detail else suffix.strip()
    return VerifyEntry(
        path=wrapper_result.path,
        status=wrapper_result.status,
        expected_name=wrapper_result.expected_name,
        detail=detail,
    )


def _bad_set_roms(path: Path, entries: list, matches: list, index: dict[str, dict]) -> list[str]:
    """Names of the archive's files that the DAT lists in its set with another
    hash, although other files in it match.

    The set is the one named like the archive, with its clones (a merged set
    holds their ROMs too), else the sets that every matched file is in.  A file
    they don't list (a readme) says nothing, nor does a ROM the DAT has no
    hash for.
    """
    matched: dict[int, set[str]] = {}
    for entry, match, _kind in matches:
        matched.setdefault(id(entry), set()).add(match.game_name.lower())
    stem = path.stem.lower()
    if stem in index["game"]:
        sets = {stem} | index["clones"].get(stem, set())
    else:
        sets = set.intersection(*matched.values())
    bad = []
    for entry in entries:
        name = (entry.get("name") or "").replace("\\", "/").rsplit("/", 1)[-1]
        listed = (index["game"].get(s, {}).get(name.lower()) for s in sets)
        if id(entry) not in matched and any(rom and (rom.sha1 or rom.crc) for rom in listed):
            bad.append(name)
    return bad


def _classify_archive_inner(path: Path, index: dict[str, dict]) -> VerifyEntry:
    """Inner-content matching for archives — the original PR #16 behavior."""
    info = archives.extract_inner_hash(path)
    if info is None:
        # Defensive — caller already gated on archive_kind, so this only fires
        # if the extension table and the dispatcher disagree.
        return VerifyEntry(path=path, status="unknown", detail="not an archive")

    if info["error"] and not info["entries"]:
        return VerifyEntry(path=path, status="unknown", detail=info["error"])

    matches: list[tuple[dict, DatEntry, str]] = []
    for entry in info["entries"]:
        sha1_hex = (entry.get("sha1") or "").lower() or None
        crc_hex = (entry.get("crc32") or "").lower() or None
        aliases = []
        match_kind = ""
        if sha1_hex and sha1_hex in index["sha1"]:
            aliases = index["sha1"][sha1_hex]
            match_kind = "sha1"
        elif crc_hex and crc_hex in index["crc"]:
            aliases = index["crc"][crc_hex]
            match_kind = "crc"
        matches.extend((entry, match, match_kind) for match in aliases)
        if not aliases:
            # The same size/name fallback as for raw files, without claiming
            # that a hashless DAT has verified their contents.
            matches.extend(
                (entry, match, "") for match in index["size"].get(entry.get("size"), [])
                if not match.sha1 and not match.crc
                and match.rom_name.lower() == (entry.get("name") or "").lower()
            )

    if not matches:
        names = ", ".join(e.get("name", "?") for e in info["entries"]) or "(empty)"
        return VerifyEntry(
            path=path, status="unknown",
            detail=f"{info['kind']}: no inner entry matches DAT ({names})",
        )

    bad = _bad_set_roms(path, info["entries"], matches, index)
    if bad:
        return VerifyEntry(
            path=path, status="bad", expected_name=bad[0],
            detail=f"{info['kind']}: hash differs from the DAT's for " + ", ".join(bad[:5])
                   + (f" and {len(bad) - 5} more" if len(bad) > 5 else ""),
        )

    # Promote to "good" if either the wrapper filename or any inner entry name
    # matches the DAT entry name; otherwise "renamed".
    inner_entry, dat_match, match_kind = next(
        ((entry, match, kind) for entry, match, kind in matches
         if (entry.get("name") or "").lower() == match.rom_name.lower()
         or (path.name.lower() == match.rom_name.lower() if info["kind"] == "chd"
             else path.stem.lower() == Path(match.rom_name).stem.lower())),
        matches[0],
    )
    inner_name = (inner_entry.get("name") or "").lower()
    dat_name = dat_match.rom_name.lower()
    wrapper_stem = path.stem.lower()
    dat_stem = Path(dat_match.rom_name).stem.lower()
    match_detail = (f"inner {match_kind} match" if match_kind else
                    "inner size and name match (DAT has no supported hash; content not verified)")

    if info["kind"] == "chd":
        # CHD DAT entries reference the .chd filename directly.
        if path.name.lower() == dat_name:
            return VerifyEntry(
                path=path, status="good", expected_name=dat_match.rom_name,
                detail="chd rawsha1 match",
            )
        return VerifyEntry(
            path=path, status="renamed", expected_name=dat_match.rom_name,
            detail=f"chd rawsha1 match — DAT calls it '{dat_match.rom_name}'",
        )

    if inner_name == dat_name or wrapper_stem == dat_stem:
        return VerifyEntry(
            path=path, status="good", expected_name=dat_match.rom_name,
            detail=f"{info['kind']}: {match_detail}",
        )
    return VerifyEntry(
        path=path, status="renamed", expected_name=dat_match.rom_name,
        detail=(
            f"{info['kind']}: {match_detail} — DAT calls it "
            f"'{dat_match.rom_name}'"
        ),
    )


def _classify(
    path: Path,
    index: dict[str, dict],
    match_mode: MatchMode = "auto",
) -> VerifyEntry:
    if archives.archive_kind(path) is not None:
        return _classify_archive(path, index, match_mode=match_mode)
    # Non-archive files always go through the wrapper-hash path — there is
    # no "inner content" to hash for a raw ROM, so ``match_mode`` only
    # affects archives.
    return _classify_by_wrapper_hash(path, index)


def verify_system(
    system_name: str,
    dat_path: Path,
    roms_dir: Path,
    match_mode: MatchMode = "auto",
) -> VerifyReport:
    """Verify every ROM under ``roms_dir/system_name`` against ``dat_path``.

    ``match_mode`` controls how archives (zip/7z/rar/gz/chd) are matched:

    * ``"inner"``   — hash the archive's inner contents (No-Intro / Redump).
    * ``"wrapper"`` — hash the archive bytes directly (TOSEC / older sets).
    * ``"auto"``    — try inner first, fall back to wrapper. Default.
    """
    report = VerifyReport(system=system_name, dat_path=dat_path)
    sys_dir = roms_dir / system_name
    if not sys_dir.exists():
        return report

    index = _index(parse_dat(dat_path))

    for path in sorted(sys_dir.rglob("*")):
        if not path.is_file():
            continue
        # Skip our own manifests
        if path.name.startswith(("_spindoctor-", ".")):
            continue
        report.entries.append(_classify(path, index, match_mode=match_mode))

    for e in report.entries:
        report.summary[e.status] = report.summary.get(e.status, 0) + 1
    return report
