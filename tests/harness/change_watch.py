"""What a command changed in a cabinet copy, from Windows' own change notices.

Scanning a 200,000-file cabinet copy after every command costs seconds of
Python, and one harness process does it for all its copies. Windows
(``ReadDirectoryChangesW``) names every file and folder created, deleted,
renamed or written under a folder, so only those paths need a look.

Notices arrive in order, so once a marker file written after the command has
been reported, everything the command did has been too. When Windows drops
notices (its buffer overflowed) the caller scans the whole copy instead.
"""
from __future__ import annotations

import os
import struct
import threading
import uuid
from typing import Dict, List, Optional, Set, Tuple

MARKER_PREFIX = ".harness-settle-"


class ChangeWatcher:
    """Relative paths (``/``-separated) changed anywhere under *root*."""

    def __init__(self, root: str):
        import ctypes
        from ctypes import wintypes as w

        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ctypes.c_void_p, w.DWORD, w.DWORD, w.HANDLE]
        k.CreateFileW.restype = w.HANDLE
        k.ReadDirectoryChangesW.argtypes = [w.HANDLE, ctypes.c_void_p, w.DWORD, w.BOOL, w.DWORD,
                                            ctypes.POINTER(w.DWORD), ctypes.c_void_p, ctypes.c_void_p]
        k.ReadDirectoryChangesW.restype = w.BOOL
        k.CancelIoEx.argtypes = [w.HANDLE, ctypes.c_void_p]
        k.CancelIoEx.restype = w.BOOL
        k.CloseHandle.argtypes = [w.HANDLE]
        self.root = root
        self._k = k
        self._cond = threading.Condition()
        self._names: Set[str] = set()
        self._overflowed = False
        self._dead = False
        self._stop = False
        # FILE_LIST_DIRECTORY, share everything, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS
        self._handle = k.CreateFileW(root, 0x1, 0x7, None, 3, 0x02000000, None)
        if self._handle in (None, ctypes.c_void_p(-1).value):
            raise ctypes.WinError(ctypes.get_last_error())
        self._thread = threading.Thread(target=self._run, name="harness-watch", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        import ctypes
        from ctypes import wintypes as w

        buf = ctypes.create_string_buffer(1024 * 1024)
        got = w.DWORD(0)
        # FILE_NAME | DIR_NAME | SIZE | LAST_WRITE, whole tree
        flags = 0x1 | 0x2 | 0x8 | 0x10
        while not self._stop:
            ok = self._k.ReadDirectoryChangesW(self._handle, ctypes.addressof(buf), len(buf), True,
                                               flags, ctypes.byref(got), None, None)
            if self._stop:
                break
            if not ok:
                with self._cond:
                    self._overflowed = self._dead = True
                    self._cond.notify_all()
                return
            if got.value == 0:  # Windows' buffer overflowed: notices were lost
                with self._cond:
                    self._overflowed = True
                    self._cond.notify_all()
                continue
            raw, offset, found = buf.raw[:got.value], 0, []
            while True:
                nxt, _action, length = struct.unpack_from("<III", raw, offset)
                found.append(raw[offset + 12:offset + 12 + length].decode("utf-16-le", "replace").replace("\\", "/"))
                if not nxt:
                    break
                offset += nxt
            with self._cond:
                self._names.update(found)
                self._cond.notify_all()

    def settle(self, timeout: float = 30.0) -> Tuple[Set[str], bool]:
        """``(paths changed since the last call, whether notices were lost)``,
        after every change made before this call has been reported."""
        marker = MARKER_PREFIX + uuid.uuid4().hex
        path = os.path.join(self.root, marker)
        lost = False
        try:
            with open(path, "wb"):
                pass
            os.remove(path)
        except OSError:
            lost = True
        with self._cond:
            if not lost and not self._cond.wait_for(lambda: marker in self._names or self._dead, timeout):
                lost = True
            names = {n for n in self._names if not n.startswith(MARKER_PREFIX)}
            lost = lost or self._overflowed or self._dead
            self._names, self._overflowed = set(), False
        return names, lost

    def close(self) -> None:
        self._stop = True
        self._k.CancelIoEx(self._handle, None)
        self._thread.join(5)
        self._k.CloseHandle(self._handle)


def start(root: str) -> Optional[ChangeWatcher]:
    """A watcher on *root*, or ``None`` where there is none (not Windows, or
    ``SPINDOCTOR_HARNESS_SCAN=1``): the caller then scans."""
    if os.name != "nt" or os.environ.get("SPINDOCTOR_HARNESS_SCAN") == "1":
        return None
    try:
        return ChangeWatcher(root)
    except OSError:
        return None


def _under(rel: str, folders: Set[str]) -> bool:
    """Some parent folder of *rel* is in *folders*."""
    parent = rel.rpartition("/")[0]
    while parent:
        if parent in folders:
            return True
        parent = parent.rpartition("/")[0]
    return False


def changes_at(before: Dict[str, Optional[Tuple[int, int]]], root: str,
               names: Set[str]) -> List[Tuple[str, str]]:
    """``[(kind, path)]`` as ``changes_between(before, snapshot(root))`` gives,
    looking only at *names* (and inside folders added or removed among them)."""
    from .real_cabinet import snapshot

    listings: Dict[str, Set[str]] = {}

    def present(rel: str) -> bool:
        """*rel* is there under that very spelling (Windows answers for any case)."""
        parent, _sep, name = rel.rpartition("/")
        if parent not in listings:
            try:
                listings[parent] = set(os.listdir(os.path.join(root, parent) if parent else root))
            except OSError:
                listings[parent] = set()
        return name in listings[parent] and (not parent or present(parent))

    out: Set[Tuple[str, str]] = set()
    gone_folders: List[str] = []   # removed folders (or folders now files): their contents went too
    added_folders: Set[str] = set()  # new folders: scanned once, whole
    for rel in sorted(names):      # parents before their contents
        if _under(rel, added_folders):
            continue  # inside a new folder already scanned whole
        path = os.path.join(root, rel)
        if present(rel):
            if os.path.isdir(path) and not os.path.islink(path):
                # A file that became a folder is not "modified" (as changes_between).
                if rel not in before:
                    out.add(("added", rel))
                    added_folders.add(rel)
                    out.update(("added", rel + "/" + sub) for sub in snapshot(path) if rel + "/" + sub not in before)
            else:
                try:
                    st = os.stat(path, follow_symlinks=False)
                except OSError:
                    continue
                if rel not in before:
                    out.add(("added", rel))
                elif before[rel] != (st.st_size, st.st_mtime_ns):
                    out.add(("modified", rel))
                    if before[rel] is None:
                        gone_folders.append(rel)
        elif rel in before:
            out.add(("deleted", rel))
            if before[rel] is None:
                gone_folders.append(rel)
    if gone_folders:  # one pass over the snapshot, for the outermost removed folders only
        outer = set(gone_folders)
        prefixes = tuple(g + "/" for g in outer if not _under(g, outer))
        out.update(("deleted", k) for k in before if k.startswith(prefixes))
    return sorted(out, key=lambda c: (c[1], c[0]))
