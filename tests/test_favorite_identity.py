"""Favorites retain distinct Windows filenames and native XML flags."""
from pathlib import Path

import pytest

from spindoctor._utils import win_safe_stem
from spindoctor.database import GameEntry, load_database
from spindoctor.favorites import (
    FavoriteEntry, FavoriteStore, _resolve_target_names, add, rebuild, sync_native,
)
from tests.helpers import build_nes_library


@pytest.mark.parametrize("names", [
    ("A:B", "A?B"),
    ("Mario", "mario"),
    ("A:B", "A?B", "AB #2"),
])
def test_target_names_have_distinct_windows_filenames(names):
    entries = [FavoriteEntry("nes", name, name, "") for name in names]

    targets = _resolve_target_names(entries)

    stems = [win_safe_stem(name).casefold() for name in targets.values()]
    assert len(set(stems)) == len(names)


def test_rebuild_keeps_both_colliding_launchers(tmp_path, config_home):
    cfg = build_nes_library(tmp_path)
    cfg.rocketlauncher_dir = str(tmp_path / "rl")
    db = load_database("nes", cfg.databases_dir)
    for name in ("A:B", "A?B"):
        db.upsert_game(GameEntry(name=name, description=name))
    db.save()
    store = FavoriteStore()
    for name in ("A:B", "A?B"):
        add(store, "nes", name)

    summary = rebuild(store, cfg, skip_media=True)

    inis = list((Path(cfg.rocketlauncher_dir) / "Modules" / "PCLauncher" / "Favorites").glob("*.ini"))
    assert summary.entries == 2
    assert len(inis) == 2
    texts = [ini.read_text(encoding="utf-8") for ini in inis]
    for name in ("A:B", "A?B"):
        assert sum(f'-r "{name}"' in text for text in texts) == 1


def test_sync_reads_native_favorite_flag_in_utf16_xml(tmp_path, config_home):
    cfg = build_nes_library(tmp_path)
    xml = cfg.databases_dir / "nes" / "nes.xml"
    xml.write_bytes(
        '<?xml version="1.0" encoding="utf-16"?>'
        '<menu><game name="mario" favorite="1"><description>Super Mario</description>'
        '</game></menu>'.encode("utf-16")
    )
    store = FavoriteStore()

    count, warnings, _notes = sync_native(store, cfg)[:3]

    assert count == 1
    assert not warnings
    assert [(entry.system, entry.rom_name) for entry in store.entries] == [("nes", "mario")]
