"""Tests for spindoctor._utils — the shared format_bytes / free_bytes helpers.

The same `format_bytes` shape used to live three times (in `backup.py`,
`migrate.py`, and as `format_size` in `cleanup.py`) with subtly
different floor / decimal behavior. These tests pin the unified
implementation so a future refactor can't regress the bucketing.
"""
from __future__ import annotations
from pathlib import Path
from spindoctor import _utils
from spindoctor._text import write_windows_text

import ntpath
import os
import shutil
from types import SimpleNamespace

from tests.helpers import write_bytes as _write_bytes

import pytest

from spindoctor._utils import dir_size, format_bytes, free_bytes, unique_path


@pytest.mark.parametrize("value,expected", [
    (0, "0 B"),                       # zero renders as integer B
    (512, "512 B"),                   # under KB renders as integer B
    (2048, "2.0 KB"),                 # KB renders with one decimal
    (5 * 1024 * 1024, "5.0 MB"),      # MB renders with one decimal
    # 5 PB worth of bytes — still renders as a TB string, not an
    # un-translated PB unit that didn't exist in the historical code.
    (5 * 1024**5, "5120.0 TB"),
], ids=["zero", "under-kb", "kb", "mb", "clamps-at-tb"])
def test_format_bytes_units(value, expected):
    assert format_bytes(value) == expected


def test_format_bytes_backup_module_re_export_matches():
    """The historical `from .backup import format_bytes` callers must
    get back the same function the shared module owns now."""
    from spindoctor import backup
    assert backup.format_bytes is format_bytes


def test_format_bytes_migrate_module_re_export_matches():
    from spindoctor import migrate
    assert migrate.format_bytes is format_bytes


def test_cleanup_format_size_is_format_bytes():
    """`from .cleanup import format_size` was the historical alias."""
    from spindoctor import cleanup
    assert cleanup.format_size is format_bytes


def test_free_bytes_walks_up_for_nonexistent_path(tmp_path):
    """`free_bytes` is called with backup / migrate destinations that
    don't exist yet; it must report the volume's free space rather
    than 0 by walking up the parent chain.
    """
    nonexistent = tmp_path / "does" / "not" / "exist" / "yet"
    reported = free_bytes(nonexistent)
    # Free space should be > 0 on any sane test machine; matches the
    # value `shutil.disk_usage` returns for the existing tmp_path.
    actual = shutil.disk_usage(str(tmp_path)).free
    assert reported > 0
    # Same volume → same answer (within a small jitter for concurrent
    # filesystem activity). Pin to within 1 GB so the test doesn't flake.
    assert abs(reported - actual) < 1024**3


def test_free_bytes_returns_zero_on_oserror(monkeypatch, tmp_path):
    """If `shutil.disk_usage` raises OSError, the helper returns 0
    rather than propagating — callers use this for hints, not gates.
    """
    def boom(_p):
        raise OSError("no")

    monkeypatch.setattr(shutil, "disk_usage", boom)
    assert free_bytes(tmp_path) == 0


def test_unique_path_returns_free_path_unchanged(tmp_path):
    target = tmp_path / "Emulators.20260614_174635.bak"
    assert unique_path(target) == target


def test_unique_path_never_returns_an_existing_file(tmp_path):
    """Backups stamped in the same second must not overwrite each other."""
    first = tmp_path / "Emulators.20260614_174635.bak"
    first.write_text("one", encoding="utf-8")
    second = unique_path(first)
    assert second.name == "Emulators.20260614_174635_2.bak"
    second.write_text("two", encoding="utf-8")
    assert unique_path(first).name == "Emulators.20260614_174635_3.bak"
    assert first.read_text(encoding="utf-8") == "one"


def test_unique_path_appends_counter_to_folder_names(tmp_path):
    folder = tmp_path / "scrub-20260614_174635"
    folder.mkdir()
    assert unique_path(folder).name == "scrub-20260614_174635_2"


def test_dir_size_handles_files_trees_and_missing_paths(tmp_path):
    assert dir_size(tmp_path / "missing") == 0
    first = tmp_path / "first"
    first.write_bytes(b"123")
    child = tmp_path / "child"
    child.mkdir()
    (child / "second").write_bytes(b"4567")
    assert dir_size(first) == 3
    assert dir_size(tmp_path) == 7


def test_dir_size_skips_unreadable_files(tmp_path, monkeypatch):
    import os

    unreadable = tmp_path / "unreadable"
    unreadable.write_bytes(b"123")
    (tmp_path / "readable").write_bytes(b"4567")
    real_scandir = os.scandir

    class Entry:
        def __init__(self, entry):
            self._entry = entry
            self.name, self.path = entry.name, entry.path

        def is_dir(self, **kwargs):
            return self._entry.is_dir(**kwargs)

        def is_symlink(self):
            return self._entry.is_symlink()

        def stat(self, **kwargs):
            if self.name == "unreadable":
                raise PermissionError("test permission error")
            return self._entry.stat(**kwargs)

    class Listing:
        def __init__(self, path):
            self._it = real_scandir(path)

        def __enter__(self):
            return (Entry(e) for e in self._it)

        def __exit__(self, *exc):
            self._it.close()

    monkeypatch.setattr(_utils.os, "scandir", Listing)
    assert dir_size(tmp_path) == 4


def _tree(root):
    """{relative path: bytes or None for a folder} under *root*."""
    return {p.relative_to(root).as_posix(): (p.read_bytes() if p.is_file() else None)
            for p in sorted(root.rglob("*"))}


def _sample_tree(root):
    for rel in ["a.txt", "Media/x/1.png", "Media/x/2.png", "Media/y/deep/3.png", "skip.lock", "Media/z.lock"]:
        _write_bytes(root / rel, rel.encode())
    (root / "Empty" / "Inner").mkdir(parents=True)
    for i in range(700):  # more than one batch of files
        _write_bytes(root / "Many" / "f{:03d}.ini".format(i), str(i).encode())


def test_copy_tree_copies_what_copytree_copies(tmp_path):
    import os

    src = tmp_path / "src"
    _sample_tree(src)
    os.utime(src / "a.txt", (1_000_000_000, 1_000_000_000))
    shutil.copytree(src, tmp_path / "expected")
    assert _utils.copy_tree(src, tmp_path / "got", workers=3) == str(tmp_path / "got")
    assert _tree(tmp_path / "got") == _tree(tmp_path / "expected")
    assert (tmp_path / "got" / "a.txt").stat().st_mtime == 1_000_000_000  # copy2 keeps dates


def test_copy_tree_ignore_and_existing_destination_match_copytree(tmp_path):
    src = tmp_path / "src"
    _sample_tree(src)
    ignore = shutil.ignore_patterns("*.lock")
    shutil.copytree(src, tmp_path / "expected", ignore=ignore)
    _utils.copy_tree(src, tmp_path / "got", ignore=ignore)
    assert _tree(tmp_path / "got") == _tree(tmp_path / "expected")
    assert "skip.lock" not in _tree(tmp_path / "got")

    with pytest.raises(FileExistsError):
        _utils.copy_tree(src, tmp_path / "got")
    _write_bytes(tmp_path / "got" / "a.txt", b"old")
    _write_bytes(tmp_path / "got" / "kept.txt", b"mine")
    _utils.copy_tree(src, tmp_path / "got", dirs_exist_ok=True)
    assert (tmp_path / "got" / "a.txt").read_bytes() == b"a.txt"
    assert (tmp_path / "got" / "kept.txt").read_bytes() == b"mine"


def test_copy_tree_copies_the_rest_and_names_every_file_it_could_not(tmp_path, monkeypatch):
    src = tmp_path / "src"
    _sample_tree(src)
    real_copy2 = shutil.copy2

    def copy2(a, b, **kwargs):
        if a.endswith(("1.png", "f500.ini")):
            raise PermissionError("in use")
        return real_copy2(a, b, **kwargs)

    monkeypatch.setattr(_utils.shutil, "copy2", copy2)
    with pytest.raises(shutil.Error) as caught:
        _utils.copy_tree(src, tmp_path / "got")
    failed = sorted(Path(e[0]).name for e in caught.value.args[0])
    assert failed == ["1.png", "f500.ini"]
    assert (tmp_path / "got" / "Media" / "x" / "2.png").is_file()
    assert len(list((tmp_path / "got" / "Many").iterdir())) == 699


@pytest.mark.parametrize("written,kept", [(b"whole", True), (b"who\0\0", False), (b"who", False)])
def test_copy_tree_keeps_a_copy_only_when_it_is_whole(tmp_path, monkeypatch, written, kept):
    """A drive can refuse a file's date. Windows makes a copy full size before it fills it."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.txt").write_bytes(b"whole")

    def refused(_src, dest):
        Path(dest).write_bytes(written)
        raise PermissionError(13, "Access is denied")
    monkeypatch.setattr(shutil, "copy2", refused)
    if kept:
        _utils.copy_tree(tmp_path / "src", tmp_path / "got", sturdy=True)
    else:
        with pytest.raises(shutil.Error):
            _utils.copy_tree(tmp_path / "src", tmp_path / "got", sturdy=True)
    assert [p.name for p in (tmp_path / "got").iterdir()] == ["a.txt"] * kept


@pytest.mark.parametrize("sturdy", [True, False])
def test_copy_tree_uses_other_names_and_long_paths_only_when_asked(tmp_path, monkeypatch, sturdy):
    """After a kill, undoing a migration knows half a file by its own name."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.txt").write_bytes(b"whole")
    copied, lengthened, real_copy2 = [], [], shutil.copy2
    monkeypatch.setattr(shutil, "copy2", lambda a, b: (copied.append(Path(b).name), real_copy2(a, b)))
    monkeypatch.setattr(_utils, "long_path", lambda path: (lengthened.append(path), os.fspath(path))[1])
    _utils.copy_tree(tmp_path / "src", tmp_path / "got", sturdy=sturdy)
    assert [name.startswith(_utils.ATOMIC_TMP_PREFIX) for name in copied] == [sturdy]
    assert bool(lengthened) is sturdy
    assert (tmp_path / "got" / "a.txt").read_bytes() == b"whole"


def test_dir_size_names_folders_as_they_were_given(tmp_path, monkeypatch):
    """Windows's long form of a path has no ".." in it, and the caller compares paths."""
    (tmp_path / "src" / "sub").mkdir(parents=True)
    monkeypatch.setattr(_utils, "long_path", os.path.abspath)
    top, seen = os.path.join(str(tmp_path), "other", "..", "src"), []
    (tmp_path / "other").mkdir()
    _utils.dir_size(Path(top), ignore=lambda folder, _names: seen.append(folder) or [])
    assert seen == [top, os.path.join(top, "sub")]


@pytest.mark.parametrize("path,long", [
    ("M:/Arcade/ROMs", "\\\\?\\M:\\Arcade\\ROMs"),
    ("M:\\", "\\\\?\\M:\\"),
    ("\\\\nas\\arcade\\ROMs", "\\\\?\\UNC\\nas\\arcade\\ROMs"),
    ("\\\\?\\M:\\ROMs", "\\\\?\\M:\\ROMs"),
])
def test_long_paths_on_windows(monkeypatch, path, long):
    monkeypatch.setattr(_utils, "os", SimpleNamespace(name="nt", fspath=os.fspath, path=ntpath))
    assert _utils.long_path(path) == long
    plain = ntpath.normpath(path).replace("\\\\?\\", "")
    assert _utils.plain_path(long) == plain
    assert _utils.plain_path(f"[WinError 5] Access is denied: {long!r}") == (
        "[WinError 5] Access is denied: " + repr(plain))


def test_copy_tree_stops_handing_out_files_when_interrupted(tmp_path, monkeypatch):
    src = tmp_path / "src"
    _sample_tree(src)
    real_copy2 = shutil.copy2
    copied = []

    def copy2(a, b, **kwargs):
        if len(copied) == 50:
            raise KeyboardInterrupt
        copied.append(a)
        return real_copy2(a, b, **kwargs)

    monkeypatch.setattr(_utils.shutil, "copy2", copy2)
    with pytest.raises(KeyboardInterrupt):
        _utils.copy_tree(src, tmp_path / "got", workers=1)
    assert len(list((tmp_path / "got").rglob("*.*"))) < 700


def test_dir_size_legacy_aliases_share_one_implementation():
    from spindoctor import backup, fileinfo, migrate, self_doctor

    assert backup._dir_size is dir_size
    assert fileinfo._dir_size is dir_size
    assert migrate._dir_size is dir_size
    assert self_doctor._walk_size is dir_size


def test_atomic_cleanup_does_not_hide_original_failure(config_home, tmp_path, monkeypatch):
    from spindoctor import _utils
    target = _write_bytes(tmp_path / "document", b"original")
    def replace(*args):
        raise OSError("original replace failure")
    def unlink(*args):
        raise PermissionError("cleanup failure")
    monkeypatch.setattr(_utils.os, "replace", replace)
    monkeypatch.setattr(_utils.os, "unlink", unlink)
    with pytest.raises(OSError, match="original replace failure"):
        _utils.atomic_write_bytes(target, b"replacement")
    assert target.read_bytes() == b"original"


def test_relative_overlap_check_handles_legacy_windows_resolve(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    real_resolve = Path.resolve

    def legacy_resolve(path, *args, **kwargs):
        if not path.is_absolute() and not path.exists():
            return path
        return real_resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", legacy_resolve)
    assert _utils.is_within(Path("live/backups/new"), tmp_path / "live")


def test_atomic_edit_failure_leaves_live_bytes_and_no_temp_files(tmp_path, monkeypatch):
    import spindoctor._utils as utils

    path = tmp_path / "Settings.ini"
    path.write_bytes(b"original")

    def fail_replace(*args):
        raise OSError("locked")

    monkeypatch.setattr(utils.os, "replace", fail_replace)
    with pytest.raises(OSError, match="locked"):
        write_windows_text(path, "changed")
    assert path.read_bytes() == b"original"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["Settings.ini"]


@pytest.mark.parametrize("configured", [False, True])
def test_atomic_writer_uses_identifiable_temp_names(tmp_path, monkeypatch, configured):
    target = tmp_path / "settings.json"
    scratch = tmp_path / "scratch" if configured else None
    seen = []
    real_replace = _utils.os.replace

    def replace(source, dest):
        source = Path(source)
        seen.append(source)
        assert source.name.startswith("spindoctor-atomic-")
        assert source.suffix == ".tmp"
        assert source.parent == (scratch or tmp_path)
        assert source.read_bytes() == b"complete"
        real_replace(source, dest)

    monkeypatch.setattr(_utils.os, "replace", replace)
    _utils.atomic_write_bytes(target, b"complete", scratch)
    assert len(seen) == 1
    assert target.read_bytes() == b"complete"
    assert not seen[0].exists()


def test_copy_tree_can_copy_links_as_links(tmp_path):
    import os

    src = tmp_path / "src"
    _write_bytes(src / "real" / "f.txt", b"x")
    try:
        os.symlink(src / "real" / "f.txt", src / "link.txt")
        os.symlink(src / "real", src / "linkdir", target_is_directory=True)
    except OSError:
        pytest.skip("this account can't make symlinks")
    _utils.copy_tree(src, tmp_path / "links", symlinks=True)
    assert os.path.islink(tmp_path / "links" / "link.txt")
    assert os.path.islink(tmp_path / "links" / "linkdir")
    _utils.copy_tree(src, tmp_path / "followed")
    assert not os.path.islink(tmp_path / "followed" / "link.txt")
    assert (tmp_path / "followed" / "linkdir" / "f.txt").read_bytes() == b"x"


def test_a_link_back_to_its_own_folder_ends(tmp_path):
    """Followed, it would be copied into itself until the path is too long."""
    import os

    src = tmp_path / "src"
    _write_bytes(src / "a" / "f.txt", b"12345")
    _write_bytes(tmp_path / "elsewhere" / "g.txt", b"123")
    try:
        os.symlink(src, src / "a" / "loop", target_is_directory=True)
        os.symlink(tmp_path / "elsewhere", src / "linked", target_is_directory=True)
    except OSError:
        pytest.skip("this account can't make symlinks")
    with pytest.raises(shutil.Error) as caught:
        _utils.copy_tree(src, tmp_path / "got")
    assert [Path(e[0]).name for e in caught.value.args[0]] == ["loop"]
    assert _tree(tmp_path / "got") == {"a": None, "a/f.txt": b"12345", "linked": None, "linked/g.txt": b"123"}
    assert dir_size(src) == 5
    assert dir_size(src, follow_links=True) == 8
