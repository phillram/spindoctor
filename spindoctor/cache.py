"""Shared JSON-cache primitive.

SpinDoctor keeps several per-system decision caches (metadata picks,
media picks, PC title picks) under ``~/.spindoctor/<name>/<system>.json``.
The load/save/clear pattern is identical for each; this module is the
single implementation that the other modules delegate to.

A single sentinel string is reserved across all caches to record a
deliberate "skip" decision so re-runs don't keep re-prompting.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional
from ._redact import has_login, strip_login
from ._utils import atomic_write_bytes


SKIP_SENTINEL = "__skip__"

# In a cache folder that remove_saved_logins() has been through.
_NO_LOGINS_MARK = ".no-sign-in-details"


def _path(cache_dir: Path, system_name: str) -> Path:
    return cache_dir / f"{system_name}.json"


def _save_json(path: Path, data: Any) -> None:
    atomic_write_bytes(path, json.dumps(data, indent=2).encode("utf-8"))


def read_json(path: Path) -> Any:
    """Parse the cache file *path*.

    Released versions saved media URLs with the scraper account in them. Such
    a file is read, and saved again, without it. Raises OSError or ValueError.
    """
    text = path.read_text(encoding="utf-8")
    data = json.loads(text)
    if has_login(text):
        data = strip_login(data)
        try:
            _save_json(path, data)
        except OSError:
            pass
    return data


def remove_saved_logins(folder: Path, login: Optional[dict] = None) -> None:
    """Take the scraper account out of every file under *folder*, once.

    Most files of a big cache are never read again, and would keep it on
    disk. *login* is the account, for :func:`~spindoctor._redact.strip_login`.
    """
    mark = folder / _NO_LOGINS_MARK
    if not folder.is_dir() or mark.exists():
        return
    try:
        for path in folder.rglob("*.json"):
            try:
                text = path.read_text(encoding="utf-8")
                if has_login(text):
                    _save_json(path, strip_login(json.loads(text), login))
            except ValueError:
                pass   # not JSON: no reader accepts it either
        mark.touch()
    except OSError:
        pass   # a file in use: the next run tries again


def _load_path(path: Path) -> Optional[dict[str, str]]:
    try:
        data = read_json(path)
        if isinstance(data, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in data.items()):
            return data
    except (ValueError, OSError):
        pass
    return None


def load(cache_dir: Path, system_name: str) -> dict[str, str]:
    """Read a system's cache. Missing or corrupt files yield an empty dict."""
    return _load_path(_path(cache_dir, system_name)) or {}


def save(cache_dir: Path, system_name: str, data: dict[str, str]) -> None:
    """Write a system's cache, creating the directory if needed."""
    p = _path(cache_dir, system_name)
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(p, json.dumps(data, indent=2, sort_keys=True).encode("utf-8"))


def clear(cache_dir: Path, system_name: Optional[str] = None) -> int:
    """Remove cache file(s). Returns count deleted."""
    removed = 0
    if system_name:
        p = _path(cache_dir, system_name)
        if p.exists():
            p.unlink()
            removed = 1
    elif cache_dir.exists():
        for p in cache_dir.glob("*.json"):
            p.unlink()
            removed += 1
    return removed


def list_all(cache_dir: Path, system_name: Optional[str] = None) -> dict[str, dict[str, str]]:
    """Return ``{system_name: cache_dict}`` for one or every system."""
    result: dict[str, dict[str, str]] = {}
    if not cache_dir.exists():
        return result
    paths = [_path(cache_dir, system_name)] if system_name else list(cache_dir.glob("*.json"))
    for p in paths:
        data = _load_path(p)
        if data is not None:
            result[p.stem] = data
    return result
