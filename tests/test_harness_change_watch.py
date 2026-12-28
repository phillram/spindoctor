"""The harness's change watcher must report exactly what a full scan does."""
import os
import shutil
import sys
import time

import pytest

from tests.harness import change_watch
from tests.harness.real_cabinet import changes_between, snapshot

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="ReadDirectoryChangesW is Windows")


def _tree(root):
    for rel, text in (("Databases/MAME/MAME.xml", "<menu/>"), ("Media/Doom/Themes/default.zip", "zip"),
                      ("Media/Favorites/Themes/Doom.zip", "fav"), ("LEDBlinky/Controls.ini", "[pacman]"),
                      ("Old/a.txt", "a"), ("Old/sub/b.txt", "b"), ("Folder/x.txt", "x"), ("will-be-folder", "f")):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)


def _same_as_a_scan(root, before, watcher):
    names, lost = watcher.settle()
    assert not lost
    assert change_watch.changes_at(before, str(root), names) == changes_between(before, snapshot(root))


def test_every_kind_of_change_matches_a_full_scan(tmp_path):
    _tree(tmp_path)
    before = snapshot(tmp_path)
    watcher = change_watch.ChangeWatcher(str(tmp_path))
    try:
        time.sleep(0.01)
        (tmp_path / "Databases/MAME/MAME.xml").write_text("<menu><game/></menu>")      # modified
        (tmp_path / "Media/New/Themes").mkdir(parents=True)                             # added folders
        (tmp_path / "Media/New/Themes/default.zip").write_text("new")                   # added file in them
        os.remove(tmp_path / "Media/Favorites/Themes/Doom.zip")                         # deleted
        shutil.rmtree(tmp_path / "Old")                                                 # deleted folder whole
        os.replace(tmp_path / "LEDBlinky/Controls.ini", tmp_path / "LEDBlinky/tmp")     # case-only rename
        os.replace(tmp_path / "LEDBlinky/tmp", tmp_path / "LEDBlinky/controls.ini")
        os.rename(tmp_path / "Folder", tmp_path / "Renamed")                            # renamed folder
        os.remove(tmp_path / "will-be-folder")                                          # file became a folder
        (tmp_path / "will-be-folder").mkdir()
        (tmp_path / "will-be-folder/inside.txt").write_text("i")
        _same_as_a_scan(tmp_path, before, watcher)
    finally:
        watcher.close()


def test_putting_files_back_reads_as_no_change_after_a_refresh(tmp_path):
    """The sandbox puts a copy back and re-reads what it touched; the next
    command then starts with nothing pending."""
    _tree(tmp_path)
    watcher = change_watch.ChangeWatcher(str(tmp_path))
    try:
        (tmp_path / "Media/Doom/Themes/default.zip").write_text("changed")
        watcher.settle()
        before = snapshot(tmp_path)
        names, lost = watcher.settle()
        # Windows may still name folders whose last-write date it updates late; harmless.
        assert not lost
        assert change_watch.changes_at(before, str(tmp_path), names) == []
    finally:
        watcher.close()


def test_no_watcher_when_scanning_is_asked_for(monkeypatch, tmp_path):
    monkeypatch.setenv("SPINDOCTOR_HARNESS_SCAN", "1")
    assert change_watch.start(str(tmp_path)) is None
