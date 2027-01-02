"""Small shared helpers used across multiple SpinDoctor modules.

Historically `format_bytes` and `free_bytes` lived in three places —
`backup.py`, `migrate.py`, and `cleanup.py` (as `format_size`) — with
copy-paste implementations. They've now landed here, and the original
modules re-export them so existing callers (`from .backup import
format_bytes`, `from .cleanup import format_size`) keep working
without churning every call site.

Resist the urge to grow this file into a junk drawer. New helpers
belong here only when they're (a) shared by two or more modules and
(b) genuinely generic — disk-usage primitives, byte formatting, etc.
Domain-specific helpers (manifest path resolution, component
normalization) should stay in their owning module even when the
shape looks similar across modules; their semantics diverge.
"""
from __future__ import annotations

import errno
import filecmp
import hashlib
import itertools
import os
import re
import shutil
import stat
import tempfile
import time
import zlib
from pathlib import Path
from typing import Optional

# Windows refuses to rename over a file another program has open for a
# moment (a virus scanner or the search indexer reading a file just
# written): ERROR_ACCESS_DENIED (5) or ERROR_SHARING_VIOLATION (32).
_REPLACE_BUSY_WINERRORS = (5, 32)
_REPLACE_ATTEMPTS = 10
_REPLACE_RETRY_SECONDS = 0.2
ATOMIC_TMP_PREFIX = "spindoctor-atomic-"


def resolve_atomic_tmp_dir(target: Path, configured: Optional[Path]) -> Path:
    """Use a configured scratch folder only on the target's filesystem."""
    if configured is not None:
        try:
            configured.mkdir(parents=True, exist_ok=True)
            if configured.stat().st_dev == target.parent.stat().st_dev:
                return configured
        except OSError:
            pass
    return target.parent


def _replace_when_free(src: str, target: Path) -> None:
    """``os.replace``, tried again for about two seconds while Windows says
    the file is in use; any other error, or a lock that stays, is raised."""
    for attempt in range(1, _REPLACE_ATTEMPTS + 1):
        try:
            os.replace(src, target)
            return
        except OSError as exc:
            if attempt == _REPLACE_ATTEMPTS or getattr(exc, "winerror", None) not in _REPLACE_BUSY_WINERRORS:
                raise
        time.sleep(_REPLACE_RETRY_SECONDS)


def atomic_write_bytes(target: Path, data: bytes, tmp_dir: Optional[Path] = None) -> None:
    """Write complete bytes through a unique temp file, then replace the target
    (waiting out a brief lock on Windows, see :func:`_replace_when_free`)."""
    fd, tmp = tempfile.mkstemp(
        dir=resolve_atomic_tmp_dir(target, tmp_dir), prefix=ATOMIC_TMP_PREFIX, suffix=".tmp",
    )
    try:
        remaining = memoryview(data)
        while remaining:
            written = os.write(fd, remaining)
            if written <= 0:
                raise OSError("Could not complete atomic write")
            remaining = remaining[written:]
        os.close(fd)
        fd = -1
        _replace_when_free(tmp, target)
        tmp = None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                # Best-effort cleanup must not mask a failed write or replacement.
                pass


def discard(tmp) -> None:
    """Delete a temporary file, if it can be."""
    try:
        if not os.path.islink(tmp):
            os.chmod(tmp, stat.S_IREAD | stat.S_IWRITE)   # Windows won't delete a read-only file
        os.unlink(tmp)
    except OSError:
        pass


def copy_replace(src: Path, dest: Path, *, follow_symlinks: bool = True) -> None:
    """``shutil.copy2`` over *dest* in one step: the copy is made beside it and
    takes its place once whole, so a copy that fails or is cut short leaves
    *dest* as it was.

    Like ``copy2``, writes through a link at *dest*. Without *follow_symlinks*
    a link at either end is taken as the file itself: a link is copied as a
    link, and one at *dest* is replaced."""
    if follow_symlinks:
        dest = Path(os.path.realpath(dest))
        if os.path.isfile(dest) and not os.access(dest, os.W_OK):
            # Like copy2, at once: Windows refuses the rename only after two seconds of tries.
            raise PermissionError(errno.EACCES, "The file is read-only", str(dest))
    fd, tmp = tempfile.mkstemp(dir=str(dest.parent), prefix=ATOMIC_TMP_PREFIX, suffix=".tmp")
    os.close(fd)
    try:
        if not follow_symlinks and os.path.islink(src):
            os.unlink(tmp)      # a link can't be made over a file
        shutil.copy2(src, tmp, follow_symlinks=follow_symlinks)
        _replace_when_free(tmp, dest)
    except BaseException:
        discard(tmp)
        raise


def is_within(path: Path, parent: Path) -> bool:
    """Whether a resolved path is the parent itself or one of its descendants."""
    try:
        Path(os.path.abspath(path)).resolve().relative_to(Path(os.path.abspath(parent)).resolve())
        return True
    except ValueError:
        return False


def move_no_replace(src: Path, dest: Path) -> None:
    """Move to an exact path, refusing occupied files, folders and broken links."""
    if dest.exists() or dest.is_symlink():
        raise FileExistsError(f"Destination already exists: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dest))


_WIN_FILENAME_FORBIDDEN = ("\\", "/", ":", "*", "?", '"', "<", ">", "|")
_WIN_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"{prefix}{n}" for prefix in ("COM", "LPT") for n in range(10)}
)


def win_safe_stem(name: str) -> str:
    """The name, without extension, of a game's media files and PCLauncher INI.

    HyperSpin and RocketLauncher add the extension to the game's name as
    written, so a dot at the end stays: "M.U.L.E." has ``M.U.L.E..png`` and
    ``M.U.L.E..ini``.  Characters no file name can have are left out.
    """
    for ch in _WIN_FILENAME_FORBIDDEN:
        name = name.replace(ch, "")
    name = name.strip()
    without_dots = name.rstrip(".")
    if without_dots.upper() in _WIN_RESERVED_NAMES:
        return without_dots + "_"
    return name if without_dots else ""


def win_safe_folder(name: str) -> str:
    """A game's or system's name as a folder, where Windows drops a dot at the end."""
    return win_safe_stem(name).rstrip(".")


def export_safe_stem(name: str) -> str:
    """Replace forbidden filename characters for human-facing exports."""
    for ch in _WIN_FILENAME_FORBIDDEN:
        name = name.replace(ch, "_")
    return name.strip().rstrip(".") or "_"


def hash_stream(stream, *, want_sha1: bool = True, want_crc: bool = False,
                chunk: int = 1 << 20, body=None) -> tuple[Optional[str], Optional[str], int]:
    """Return (SHA1, CRC32, size), optionally feeding a second digest consumer."""
    sha1 = hashlib.sha1() if want_sha1 else None
    crc = 0
    size = 0
    while True:
        block = stream.read(chunk)
        if not block:
            break
        if sha1 is not None:
            sha1.update(block)
        if want_crc:
            crc = zlib.crc32(block, crc)
        size += len(block)
        if body is not None:
            body.update(block)
    return (
        sha1.hexdigest() if sha1 is not None else None,
        f"{crc & 0xFFFFFFFF:08x}" if want_crc else None,
        size,
    )


def format_bytes(n: int) -> str:
    """Render a non-negative byte count as a short human string.

    Examples:
        format_bytes(0)              → "0 B"
        format_bytes(512)            → "512 B"
        format_bytes(2048)           → "2.0 KB"
        format_bytes(5 * 1024**2)    → "5.0 MB"
        format_bytes(3 * 1024**4)    → "3.0 TB"

    `B` is rendered without a decimal point; every higher unit gets
    one decimal place. The loop stops at TB so anything above that
    keeps rendering in TB rather than overflowing into PB — fine for
    the cabinet-library scale this project targets.
    """
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(size)} {unit}"
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{int(n)} B"


def free_bytes(path: Path) -> int:
    """Return free space in bytes at *path* (or its nearest existing parent).

    Walks up the parent chain until an existing directory is found —
    so a destination path like ``E:\\Backups\\new-folder`` that doesn't
    exist yet still reports the free space of its parent volume.
    Returns 0 on any OS error rather than raising; callers use this
    for "are we likely to fit?" hints, not for blocking writes.
    """
    p = path
    while not p.exists():
        if p.parent == p:
            break
        p = p.parent
    try:
        return shutil.disk_usage(str(p)).free
    except OSError:
        return 0


def long_path(path) -> str:
    r"""*path* in the form Windows takes past 260 characters (``\\?\``); as it
    is on other systems. :func:`plain_path` undoes it, for a message."""
    path = os.fspath(path)
    if os.name != "nt" or path.startswith("\\\\?\\"):
        return path
    path = os.path.abspath(path)
    return "\\\\?\\" + ("UNC" + path[1:] if path.startswith("\\\\") else path)


def plain_path(text: str) -> str:
    """*text*, a path or an error with one in it, without what long_path added."""
    for slash in ("\\\\", "\\"):   # an error's text doubles them
        text = text.replace(f"{slash}{slash}?{slash}UNC", slash).replace(f"{slash}{slash}?{slash}", "")
    return text


def is_linked(entry) -> bool:
    """Whether *entry*, an ``os.DirEntry``, is a link or a Windows junction."""
    if entry.is_symlink():
        return True
    attributes = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
    return bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _followed(entry, folder, trail: tuple) -> Optional[tuple]:
    """*trail* for what is in *entry*, a folder in *folder*; None when it is a
    link back to a folder it is in, which would never end. A trail holds the
    folders each link on the way was in."""
    if not is_linked(entry):
        return trail
    trail += (Path(folder),)
    return None if any(is_within(here, Path(entry.path)) for here in trail) else trail


def dir_size(path: Path, *, follow_links: bool = False, ignore=None) -> int:
    """Total bytes in a file or tree, skipping missing or unreadable files.

    With *follow_links*, what linked folders hold counts too, as
    :func:`copy_tree` copies it; *ignore* is as it is there."""
    try:
        info = path.stat()
    except OSError:
        return 0
    if stat.S_ISREG(info.st_mode):
        return info.st_size
    total = 0
    top = long_path(path)
    pending: list = [(top, ())]
    while pending:
        directory, trail = pending.pop()
        try:
            with os.scandir(directory) as entries:
                if ignore:
                    entries = list(entries)
                    skip = set(ignore(os.fspath(path) + directory[len(top):], [e.name for e in entries]))
                    entries = [e for e in entries if e.name not in skip]
                for entry in entries:
                    try:
                        if follow_links and entry.is_dir():
                            inside = _followed(entry, directory, trail)
                            if inside is not None:
                                pending.append((entry.path, inside))
                        elif entry.is_dir(follow_symlinks=False):
                            pending.append((entry.path, trail))
                        else:
                            # The listing already holds the size (Windows reads it
                            # without opening the file); a link is followed.
                            info = Path(entry.path).stat() if entry.is_symlink() else entry.stat()
                            if stat.S_ISREG(info.st_mode):
                                total += info.st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total


# Files copied at once by copy_tree. A library is mostly small files, where
# opening and closing each one costs more than its bytes.
COPY_WORKERS = 8
_COPY_BATCH = 256


_copy_number = itertools.count(1)


def same_contents(src, copy) -> bool:
    """Whether both files can be read and hold the same bytes."""
    try:
        return filecmp.cmp(src, copy, shallow=False)
    except OSError:
        return False


def _copy_whole(src, dest) -> None:
    """``shutil.copy2``, under another name until it is whole. A copy that stops
    halfway, and maybe can't be deleted either, then never passes for the file."""
    tmp = os.path.join(os.path.dirname(dest), f"{ATOMIC_TMP_PREFIX}{os.getpid()}-{next(_copy_number)}.tmp")
    try:
        try:
            shutil.copy2(src, tmp)
        except OSError:
            # Only its date or attributes couldn't be copied? Its size doesn't
            # tell: Windows makes the copy full size before it fills it.
            if not same_contents(src, tmp):
                raise
        _replace_when_free(tmp, dest)
    except BaseException:
        discard(tmp)
        raise


def _copy_batch(pairs, sturdy: bool) -> list:
    errors = []
    for src, dest in pairs:
        try:
            (_copy_whole if sturdy else shutil.copy2)(src, dest)
        except OSError as why:
            errors.append((src, dest, str(why)))
    return errors


def copy_tree(src, dest, *, ignore=None, dirs_exist_ok: bool = False, symlinks: bool = False,
              workers: Optional[int] = None, sturdy: bool = False) -> str:
    """``shutil.copytree(src, dest)``, copying several files at once.

    Same result: folders are made as it goes, files are copied with
    ``copy2``, folders get their dates last, links are followed (or, with
    *symlinks*, copied as links), and every failure is collected into one
    ``shutil.Error`` at the end. A linked folder that leads back to one it is
    in is one of those failures: copying it would never end. Interrupted,
    it stops handing out files and waits for the ones being copied.

    With *sturdy*, a file has its own name only once it is whole, and Windows
    takes paths over 260 characters. The caller then has to do so too, and to
    pass over the temporary files (:data:`ATOMIC_TMP_PREFIX`) a kill leaves."""
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout

    named, made = os.fspath(src), os.fspath(dest)
    src, dest = (long_path(src), long_path(dest)) if sturdy else (named, made)
    errors: list = []
    folders: list = []
    workers = max(1, workers or COPY_WORKERS)
    pool = ThreadPoolExecutor(max_workers=workers)
    pending: list = []
    batch: list = []

    def drain(limit: int) -> None:
        while len(pending) > limit:
            while True:
                try:
                    # In short waits: Windows can't interrupt an endless one with Ctrl+C.
                    errors.extend(pending[0].result(timeout=0.5))
                    break
                except FutureTimeout:
                    continue
            pending.pop(0)

    try:
        stack: list = [(src, dest, ())]
        while stack:
            here, there, trail = stack.pop()
            try:
                with os.scandir(here) as it:
                    entries = list(it)
                skip = set(ignore(named + here[len(src):], [e.name for e in entries])) if ignore else set()
                os.makedirs(there, exist_ok=dirs_exist_ok)
            except OSError as why:
                if here == src:
                    if isinstance(why.filename, str):
                        why.filename = plain_path(why.filename)
                    raise  # as copytree: the top folder itself
                errors.append((here, there, str(why)))
                continue
            folders.append((here, there))
            for entry in entries:
                if entry.name in skip:
                    continue
                target = os.path.join(there, entry.name)
                try:
                    if symlinks and entry.is_symlink():
                        os.symlink(os.readlink(entry.path), target, target_is_directory=entry.is_dir())
                        shutil.copystat(entry.path, target, follow_symlinks=False)
                        continue
                    is_dir = entry.is_dir()
                    inside = _followed(entry, here, trail) if is_dir else None
                except OSError as why:
                    errors.append((entry.path, target, str(why)))
                    continue
                if is_dir:
                    if inside is None:
                        errors.append((entry.path, target, "this link leads back to a folder it is in"))
                    else:
                        stack.append((entry.path, target, inside))
                    continue
                batch.append((entry.path, target))
                if len(batch) >= _COPY_BATCH:
                    pending.append(pool.submit(_copy_batch, batch, sturdy))
                    batch = []
                    drain(4 * workers)
        if batch:
            pending.append(pool.submit(_copy_batch, batch, sturdy))
        drain(0)
    except BaseException:
        for future in pending:
            future.cancel()
        raise
    finally:
        pool.shutdown(wait=True)
    for here, there in reversed(folders):
        try:
            shutil.copystat(here, there)
        except OSError as why:
            # Windows can refuse a folder's times; copytree lets that pass too.
            if getattr(why, "winerror", None) is None:
                errors.append((here, there, str(why)))
    if errors:
        raise shutil.Error([tuple(map(plain_path, error)) for error in errors])
    return made


def unique_path(path: Path) -> Path:
    """Return *path*, or the first free ``<stem>_2<suffix>``, ``<stem>_3<suffix>``, … sibling.

    Backup names carry a ``YYYYMMDD_HHMMSS`` stamp, which only has
    one-second resolution, so two backups written in the same second
    would otherwise overwrite each other. ``Emulators.20260614_174635.bak``
    becomes ``Emulators.20260614_174635_2.bak``; a folder such as
    ``scrub-20260614_174635`` becomes ``scrub-20260614_174635_2``.
    """
    if not path.exists():
        return path
    n = 2
    while True:
        candidate = path.with_name(f"{path.stem}_{n}{path.suffix}")
        if not candidate.exists():
            return candidate
        n += 1


def numbered_path_key(path: Path) -> tuple:
    """Sort timestamped names and unique_path counters numerically."""
    return tuple((1, int(part)) if part.isdecimal() else (0, part)
                 for part in re.split(r"(\d+)", path.name))
