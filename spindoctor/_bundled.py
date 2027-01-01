"""The wheel media that comes with SpinDoctor: logos, backgrounds, music, videos, and themes.

From source it's the files in ``assets``. A one-file EXE unpacks its data files
at every start, and this is most of its size, so there each file is a module
instead (``build/build_windows.py`` writes them): a module stays inside the EXE
until something imports it.
"""
from __future__ import annotations

import importlib
import importlib.util
import re
import shutil
import sys
from pathlib import Path
from typing import Optional

from ._utils import atomic_write_bytes

ASSETS = Path(__file__).parent / "assets"


def media_module(filename: str) -> str:
    """The module that holds *filename* in a one-file EXE."""
    return "spindoctor_media_" + re.sub(r"\W", "_", filename)


def find_media(filename: str) -> Optional[Path]:
    """Where *filename* is, or None if it didn't come with SpinDoctor.

    In an EXE there is no file at that path: read it with :func:`read_media` or
    :func:`copy_media`.
    """
    path = ASSETS / filename
    if path.is_file() or importlib.util.find_spec(media_module(filename)) is not None:
        return path
    return None


def read_media(path: Path) -> bytes:
    """The contents of a file :func:`find_media` found."""
    if path.is_file():
        return path.read_bytes()
    name = media_module(path.name)
    try:
        return importlib.import_module(name).DATA
    finally:
        sys.modules.pop(name, None)    # a video is up to 17 MB: don't keep it


def copy_media(path: Path, dest: Path) -> None:
    """Copy a file :func:`find_media` found to *dest*."""
    if path.is_file():
        shutil.copy2(path, dest)
    else:
        atomic_write_bytes(dest, read_media(path))
