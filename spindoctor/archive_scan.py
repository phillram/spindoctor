"""Find ROM archives that RocketLauncher unpacks but can't find a game in.

RocketLauncher looks inside an archive only when 7z is on for the wheel and the
emulator's module unpacks archives (``7z()``). MAME and many others open the
archive themselves, so nothing in it has to be in ``Rom_Extension``. When
RocketLauncher does unpack, one file with an accepted extension is enough, and
Skip Checks turns even that check off.
"""
from __future__ import annotations

import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

_ARCHIVE_SUFFIXES = frozenset({".zip", ".7z", ".rar"})


@dataclass
class ArchiveExtMismatch:
    archive_name: str
    inner_extensions: list[str]
    accepted_extensions: list[str]  # empty when RocketLauncher isn't set up


@dataclass
class SystemExtScanResult:
    system_name: str
    rom_dir: Path
    archives_scanned: int = 0
    archives_not_unpacked: int = 0  # the emulator gets them as they are, or nothing is checked
    mismatches: list[ArchiveExtMismatch] = field(default_factory=list)
    scan_errors: list[str] = field(default_factory=list)

    @property
    def has_mismatches(self) -> bool:
        return bool(self.mismatches)


def _inner_extensions_zip(path: Path) -> list[str]:
    with zipfile.ZipFile(path, "r") as z:
        return sorted({
            Path(n).suffix.lower().lstrip(".")
            for n in z.namelist()
            if not n.endswith("/") and Path(n).suffix
        })


def _inner_extensions_7z(path: Path) -> list[str]:
    import py7zr  # optional dep: spindoctor[archives]
    with py7zr.SevenZipFile(path, mode="r") as z:
        return sorted({
            Path(n).suffix.lower().lstrip(".")
            for n in z.getnames()
            if Path(n).suffix
        })


def _inner_extensions_rar(path: Path) -> list[str]:
    import rarfile  # optional dep: spindoctor[archives]
    with rarfile.RarFile(path) as z:
        return sorted({
            Path(n).suffix.lower().lstrip(".")
            for n in z.namelist()
            if not n.endswith("/") and Path(n).suffix
        })


def _peek_archive(path: Path) -> Optional[list[str]]:
    """Return extensions of files inside *path*. Returns None on error or unsupported format."""
    suffix = path.suffix.lower()
    try:
        if suffix == ".zip":
            return _inner_extensions_zip(path)
        if suffix == ".7z":
            return _inner_extensions_7z(path)
        if suffix == ".rar":
            return _inner_extensions_rar(path)
    except Exception:
        return None
    return None


class UnpackRules:
    """What RocketLauncher does with an archive, from its settings and modules."""

    def __init__(self, rocketlauncher_dir: Path):
        from .health import _UnpackLook
        from .rl_rom_paths import _RomLookup

        self._rl = _RomLookup(rocketlauncher_dir)
        self._look = _UnpackLook(self._rl)

    def for_system(self, system_name: str) -> Callable[[str], Optional[list[str]]]:
        """A function from a game's name to the extensions RocketLauncher looks
        for inside its archive, or None when it doesn't look inside at all."""
        overrides = self._rl.game_overrides(system_name)

        def accepted(game: str) -> Optional[list[str]]:
            src, _other = self._rl.game_source(system_name, game, overrides)
            if src is None or src.stops or not self._look.unpacks(src, self._look.module(src, game)):
                return None
            if self._rl.launch_settings(src.system)[0].lower() not in ("", "false"):
                return None
            archives = self._look.archive_exts(src.system)
            return sorted(e for e in src.exts if e and e not in archives)

        return accepted


def scan_system_archive_extensions(
    system_name: str,
    rom_dir: Path,
    accepted: Optional[Callable[[str], Optional[list[str]]]],
) -> SystemExtScanResult:
    """Scan *rom_dir* for archives that hold no file RocketLauncher accepts.

    *accepted* comes from :meth:`UnpackRules.for_system`. When it is None
    (RocketLauncher config unavailable), the scan still runs and reports every
    archive's extensions — the caller should note no comparison was possible.
    """
    result = SystemExtScanResult(system_name=system_name, rom_dir=rom_dir)

    if not rom_dir.exists():
        return result

    for f in sorted(rom_dir.iterdir()):
        if f.suffix.lower() not in _ARCHIVE_SUFFIXES or f.is_dir():
            continue
        result.archives_scanned += 1
        wanted = accepted(f.stem) if accepted is not None else []
        if wanted is None:
            result.archives_not_unpacked += 1
            continue
        inner = _peek_archive(f)
        if inner is None:
            result.scan_errors.append(f.name)
        elif not set(inner) & set(wanted):
            result.mismatches.append(ArchiveExtMismatch(
                archive_name=f.name,
                inner_extensions=inner,
                accepted_extensions=wanted,
            ))

    return result
