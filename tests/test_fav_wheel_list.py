"""`fav add` / `fav remove` and a wheel's own HyperSpin favorites list.

HyperSpin keeps each wheel's favorites (the Favorites button inside the
wheel) in ``Databases/<System>/favorites.txt``.  ``fav add`` writes that list
by default, ``--wheel favorites`` only the cross-system Favorites wheel's
store and ``--wheel both`` both; ``fav remove`` takes a game off both unless
told otherwise, so the next rebuild doesn't import it back.
"""
from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from spindoctor.config import Config, save_config


CRLF_LIST = b"My House\r\nDoom 64\r\n"


def _layout(tmp_path):
    """A HyperSpin tree with a Doom wheel (three games) and a MAME wheel."""
    hs = tmp_path / "hs"
    roms = tmp_path / "roms"
    for sys_name, games in (
        ("Doom", (("Doom II", "Doom II - Hell on Earth"), ("My House", "My House"),
                  ("Doom 64", "Doom 64"))),
        ("MAME", (("pacman", "Pac-Man"),)),
    ):
        (roms / sys_name).mkdir(parents=True)
        db_dir = hs / "Databases" / sys_name
        db_dir.mkdir(parents=True)
        body = "".join(
            f'<game name="{name}"><description>{desc}</description></game>'
            for name, desc in games
        )
        (db_dir / f"{sys_name}.xml").write_text(f"<menu>{body}</menu>", encoding="utf-8")
    return hs, roms


def _config(tmp_path):
    hs, roms = _layout(tmp_path)
    cfg = Config()
    cfg.roms_dir = str(roms)
    cfg.hyperspin_dir = str(hs)
    save_config(cfg)
    return cfg, hs


def _store():
    from spindoctor.favorites import FavoriteStore
    return FavoriteStore()


def _wheel_list(hs, system="Doom"):
    return hs / "Databases" / system / "favorites.txt"


# ─── add ─────────────────────────────────────────────────────────────────────


def test_add_defaults_to_the_games_own_wheel(config_home, tmp_path):
    from spindoctor.favorites import add_favorite
    cfg, hs = _config(tmp_path)
    store = _store()
    change = add_favorite(store, cfg, "Doom", "Doom II")
    assert change.wheel == "own"
    assert change.wheel_changed and change.wheel_created
    assert _wheel_list(hs).read_bytes() == b"Doom II\r\n"
    assert store.entries == [] and change.store_changed is False


def test_add_appends_with_crlf_and_keeps_existing_bytes(config_home, tmp_path):
    from spindoctor.favorites import add_favorite
    cfg, hs = _config(tmp_path)
    _wheel_list(hs).write_bytes(CRLF_LIST)
    change = add_favorite(_store(), cfg, "Doom", "Doom II")
    assert change.wheel_changed and not change.wheel_created
    assert _wheel_list(hs).read_bytes() == CRLF_LIST + b"Doom II\r\n"


def test_add_after_a_last_line_without_line_break(config_home, tmp_path):
    from spindoctor.favorites import add_favorite
    cfg, hs = _config(tmp_path)
    _wheel_list(hs).write_bytes(b"My House")
    add_favorite(_store(), cfg, "Doom", "Doom II")
    assert _wheel_list(hs).read_bytes() == b"My House\r\nDoom II\r\n"


def test_add_keeps_a_list_that_uses_lf(config_home, tmp_path):
    from spindoctor.favorites import add_favorite
    cfg, hs = _config(tmp_path)
    _wheel_list(hs).write_bytes(b"My House\n")
    add_favorite(_store(), cfg, "Doom", "Doom II")
    assert _wheel_list(hs).read_bytes() == b"My House\nDoom II\n"


def test_add_to_an_empty_list_hyperspin_left(config_home, tmp_path):
    from spindoctor.favorites import add_favorite
    cfg, hs = _config(tmp_path)
    _wheel_list(hs).write_bytes(b"")
    change = add_favorite(_store(), cfg, "Doom", "Doom II")
    assert change.wheel_changed and not change.wheel_created
    assert _wheel_list(hs).read_bytes() == b"Doom II\r\n"


@pytest.mark.parametrize("encoding,bom", [
    ("utf-8-sig", b"\xef\xbb\xbf"),
    ("utf-16-le", b"\xff\xfe"),
    ("utf-16-be", b"\xfe\xff"),
])
def test_add_keeps_a_bom_and_the_lists_encoding(config_home, tmp_path, encoding, bom):
    from spindoctor.favorites import add_favorite
    cfg, hs = _config(tmp_path)
    codec = "utf-8" if encoding == "utf-8-sig" else encoding
    old = bom + "My House\r\n".encode(codec)
    _wheel_list(hs).write_bytes(old)
    add_favorite(_store(), cfg, "Doom", "Doom II")
    assert _wheel_list(hs).read_bytes() == old + "Doom II\r\n".encode(codec)


def test_add_keeps_ansi_bytes_of_other_names(config_home, tmp_path):
    from spindoctor.favorites import add_favorite
    cfg, hs = _config(tmp_path)
    old = "Pok\xe9mon Doom\r\n".encode("cp1252")
    _wheel_list(hs).write_bytes(old)
    add_favorite(_store(), cfg, "Doom", "Doom II")
    assert _wheel_list(hs).read_bytes() == old + b"Doom II\r\n"


def test_add_writes_to_an_existing_list_in_any_case(config_home, tmp_path):
    from spindoctor.favorites import add_favorite
    cfg, hs = _config(tmp_path)
    capital = hs / "Databases" / "Doom" / "Favorites.txt"
    capital.write_bytes(CRLF_LIST)
    change = add_favorite(_store(), cfg, "Doom", "Doom II")
    names = [p.name for p in (hs / "Databases" / "Doom").iterdir() if p.suffix == ".txt"]
    assert names == ["Favorites.txt"]
    assert change.wheel_list.name == "Favorites.txt"
    assert capital.read_bytes() == CRLF_LIST + b"Doom II\r\n"


def test_add_skips_a_name_already_listed(config_home, tmp_path):
    from spindoctor.favorites import add_favorite
    cfg, hs = _config(tmp_path)
    _wheel_list(hs).write_bytes(CRLF_LIST)
    before = _wheel_list(hs).stat().st_mtime_ns
    change = add_favorite(_store(), cfg, "Doom", "My House")
    assert change.wheel_changed is False
    assert _wheel_list(hs).read_bytes() == CRLF_LIST
    assert _wheel_list(hs).stat().st_mtime_ns == before


def test_add_writes_the_wheels_own_spelling(config_home, tmp_path):
    from spindoctor.favorites import add_favorite
    cfg, hs = _config(tmp_path)
    change = add_favorite(_store(), cfg, "Doom", "doom ii")
    assert change.rom_name == "Doom II"
    assert _wheel_list(hs).read_bytes() == b"Doom II\r\n"


@pytest.mark.parametrize("system,rom,message", [
    ("Doom", "Quake", "isn't a game on the Doom wheel"),
    ("Hexen", "Hexen", "No 'Hexen' wheel"),
    ("Favorites", "Doom II", "wheel SpinDoctor builds"),
    ("Most Played", "Doom II", "wheel SpinDoctor builds"),
])
def test_add_refuses_and_writes_nothing(config_home, tmp_path, system, rom, message):
    from spindoctor.favorites import WheelFavoritesError, add_favorite
    cfg, hs = _config(tmp_path)
    (hs / "Databases" / "Favorites").mkdir()
    store = _store()
    for wheel in ("own", "both"):
        with pytest.raises(WheelFavoritesError, match=message):
            add_favorite(store, cfg, system, rom, wheel=wheel)
    assert store.entries == []
    assert not list((hs / "Databases").rglob("favorites.txt"))


def test_add_refuses_without_hyperspin_dir(config_home, tmp_path):
    from spindoctor.favorites import WheelFavoritesError, add_favorite
    with pytest.raises(WheelFavoritesError, match="hyperspin_dir"):
        add_favorite(_store(), Config(), "Doom", "Doom II")


def test_add_favorites_wheel_only_leaves_the_wheels_list(config_home, tmp_path):
    from spindoctor.favorites import add_favorite
    cfg, hs = _config(tmp_path)
    store = _store()
    # As before: the Favorites wheel takes any name, even of a wheel not set up.
    change = add_favorite(store, cfg, "Hexen", "hexen", wheel="favorites",
                          display_name="Hexen")
    assert change.store_changed is True
    assert store.find("Hexen", "hexen").display_name == "Hexen"
    assert change.wheel_list is None and change.wheel_changed is False
    assert not list((hs / "Databases").rglob("favorites.txt"))


def test_add_both_writes_list_and_store_with_the_games_description(config_home, tmp_path):
    from spindoctor.favorites import add_favorite
    cfg, hs = _config(tmp_path)
    store = _store()
    change = add_favorite(store, cfg, "Doom", "doom ii", wheel="both")
    assert change.wheel_changed and change.store_changed
    assert _wheel_list(hs).read_bytes() == b"Doom II\r\n"
    entry = store.find("Doom", "Doom II")
    assert entry is not None and entry.display_name == "Doom II - Hell on Earth"
    again = add_favorite(store, cfg, "Doom", "Doom II", wheel="both")
    assert again.wheel_changed is False and again.store_changed is False
    assert len(store.entries) == 1


def test_own_wheel_add_reaches_the_favorites_wheel_at_sync(config_home, tmp_path):
    from spindoctor.favorites import add_favorite, sync_native
    cfg, _hs = _config(tmp_path)
    store = _store()
    add_favorite(store, cfg, "Doom", "Doom II")
    added, warns, _notes = sync_native(store, cfg)[:3]
    assert added == 1 and warns == []
    assert store.find("Doom", "Doom II").display_name == "Doom II - Hell on Earth"


def test_add_rejects_an_unknown_wheel_choice(config_home, tmp_path):
    from spindoctor.favorites import add_favorite
    cfg, _hs = _config(tmp_path)
    with pytest.raises(ValueError):
        add_favorite(_store(), cfg, "Doom", "Doom II", wheel="everywhere")


def test_add_display_name_for_own_wheel_only_gets_a_note(config_home, tmp_path):
    from spindoctor.favorites import add_favorite
    cfg, _hs = _config(tmp_path)
    change = add_favorite(_store(), cfg, "Doom", "Doom II", display_name="D2")
    assert any("--display-name" in n for n in change.notes)


def test_add_refuses_a_name_the_lists_encoding_cant_hold(config_home, tmp_path):
    from spindoctor.favorites import WheelFavoritesError, add_favorite
    cfg, hs = _config(tmp_path)
    db = hs / "Databases" / "Doom" / "Doom.xml"
    db.write_text('<menu><game name="東方"><description>x</description></game></menu>',
                  encoding="utf-8")
    old = "Pok\xe9mon\r\n".encode("cp1252")
    _wheel_list(hs).write_bytes(old)
    with pytest.raises(WheelFavoritesError, match="encoding"):
        add_favorite(_store(), cfg, "Doom", "東方")
    assert _wheel_list(hs).read_bytes() == old


def test_add_leaves_a_damaged_utf16_list_alone(config_home, tmp_path):
    from spindoctor.favorites import WheelFavoritesError, add_favorite
    cfg, hs = _config(tmp_path)
    damaged = b"\xff\xfeM\x00y\x00 "  # odd length
    _wheel_list(hs).write_bytes(damaged)
    with pytest.raises(WheelFavoritesError):
        add_favorite(_store(), cfg, "Doom", "Doom II")
    assert _wheel_list(hs).read_bytes() == damaged


# ─── remove ──────────────────────────────────────────────────────────────────


def test_remove_defaults_to_both_and_stays_removed_after_sync(config_home, tmp_path):
    from spindoctor.favorites import add, remove_favorite, sync_native
    cfg, hs = _config(tmp_path)
    _wheel_list(hs).write_bytes(b"My House\r\nDoom II\r\nDoom 64\r\n")
    store = _store()
    add(store, "Doom", "Doom II", "Doom II - Hell on Earth")
    change = remove_favorite(store, cfg, "Doom", "Doom II")
    assert change.wheel == "both"
    assert change.wheel_changed and change.store_changed
    assert _wheel_list(hs).read_bytes() == b"My House\r\nDoom 64\r\n"
    assert store.find("Doom", "Doom II") is None
    sync_native(store, cfg)
    assert store.find("Doom", "Doom II") is None
    assert change.notes == []


def test_remove_matches_any_case_and_keeps_other_bytes(config_home, tmp_path):
    from spindoctor.favorites import remove_favorite
    cfg, hs = _config(tmp_path)
    old = "Pok\xe9mon\r\n  doom ii \r\nMy House".encode("cp1252")
    _wheel_list(hs).write_bytes(old)
    remove_favorite(_store(), cfg, "Doom", "Doom II", wheel="own")
    assert _wheel_list(hs).read_bytes() == "Pok\xe9mon\r\nMy House".encode("cp1252")


def test_remove_keeps_a_utf16_bom_when_the_first_line_goes(config_home, tmp_path):
    from spindoctor.favorites import remove_favorite
    cfg, hs = _config(tmp_path)
    _wheel_list(hs).write_bytes(b"\xff\xfe" + "Doom II\r\nMy House\r\n".encode("utf-16-le"))
    remove_favorite(_store(), cfg, "Doom", "Doom II", wheel="own")
    assert _wheel_list(hs).read_bytes() == b"\xff\xfe" + "My House\r\n".encode("utf-16-le")


def test_remove_of_the_last_name_leaves_an_empty_file(config_home, tmp_path):
    from spindoctor.favorites import remove_favorite
    cfg, hs = _config(tmp_path)
    _wheel_list(hs).write_bytes(b"\xef\xbb\xbfDoom II\r\n\r\n")
    change = remove_favorite(_store(), cfg, "Doom", "Doom II")
    assert change.wheel_changed
    assert _wheel_list(hs).read_bytes() == b""


def test_remove_own_only_says_the_favorites_wheel_still_has_it(config_home, tmp_path):
    from spindoctor.favorites import add, remove_favorite
    cfg, hs = _config(tmp_path)
    _wheel_list(hs).write_bytes(b"Doom II\r\n")
    store = _store()
    add(store, "Doom", "Doom II")
    change = remove_favorite(store, cfg, "Doom", "Doom II", wheel="own")
    assert change.wheel_changed and not change.store_changed
    assert store.find("Doom", "Doom II") is not None
    assert any("still on the Favorites wheel" in n for n in change.notes)


def test_remove_favorites_only_warns_the_rebuild_brings_it_back(config_home, tmp_path):
    from spindoctor.favorites import add, remove_favorite, sync_native
    cfg, hs = _config(tmp_path)
    _wheel_list(hs).write_bytes(b"Doom II\r\n")
    store = _store()
    add(store, "Doom", "Doom II")
    change = remove_favorite(store, cfg, "Doom", "Doom II", wheel="favorites")
    assert change.store_changed and not change.wheel_changed
    assert _wheel_list(hs).read_bytes() == b"Doom II\r\n"
    assert any("favorites.txt" in n and "fav rebuild" in n and "--wheel both" in n
               for n in change.notes)
    # ...and it does come back, which is what the note is for.
    sync_native(store, cfg)
    assert store.find("Doom", "Doom II") is not None


def test_remove_takes_every_hyperspin_mark_off(config_home, tmp_path):
    """A game marked favorite="1" came back at the next refresh."""
    from spindoctor.favorites import change_lines, remove_favorite, sync_native
    cfg, hs = _config(tmp_path)
    db_dir = hs / "Databases" / "Doom"
    before = (b'<menu>\r\n  <game name="Doom II" favorite="1" index="true"><description>D2</description></game>\r\n'
              b'  <game name="My House" favorite="1"/>\r\n</menu>')
    (db_dir / "Doom.xml").write_bytes(before)
    (db_dir / "Doom_Favorites.ini").write_bytes(b"[Favorites]\r\nDoom II\r\n")
    # Its copy on a wheel SpinDoctor built.
    (hs / "Databases" / "Most Played").mkdir()
    (hs / "Databases" / "Most Played" / "Most Played.xml").write_bytes(before)
    store = _store()
    sync_native(store, cfg)
    preview = remove_favorite(store, cfg, "Doom", "Doom II", dry_run=True)
    assert [p.name for p in preview.unmarked] == ["Doom_Favorites.ini", "Doom.xml"]
    assert (db_dir / "Doom.xml").read_bytes() == before

    change = remove_favorite(_store(), cfg, "Doom", "Doom II")
    assert (db_dir / "Doom.xml").read_bytes() == before.replace(b' favorite="1"', b"", 1)
    assert (db_dir / "Doom_Favorites.ini").read_bytes() == b"[Favorites]\r\n"
    assert [p.read_bytes() for p in db_dir.glob("Doom.*.bak")] == [before]
    assert [kind for kind, _text in change_lines(change, removing=True)] == ["-", "-", "="]
    store = _store()
    sync_native(store, cfg)
    assert [e.rom_name for e in store.entries] == ["My House"]


def test_remove_both_still_works_when_the_wheel_is_gone(config_home, tmp_path):
    from spindoctor.favorites import add, remove_favorite
    cfg, _hs = _config(tmp_path)
    store = _store()
    add(store, "Hexen", "hexen")
    change = remove_favorite(store, cfg, "Hexen", "hexen")
    assert change.store_changed and change.wheel_list is None
    assert store.entries == []


def test_remove_own_refuses_a_wheel_that_isnt_there(config_home, tmp_path):
    from spindoctor.favorites import WheelFavoritesError, remove_favorite
    cfg, _hs = _config(tmp_path)
    with pytest.raises(WheelFavoritesError, match="No 'Hexen' wheel"):
        remove_favorite(_store(), cfg, "Hexen", "hexen", wheel="own")


def test_remove_nothing_to_do(config_home, tmp_path):
    from spindoctor.favorites import change_lines, remove_favorite
    cfg, hs = _config(tmp_path)
    change = remove_favorite(_store(), cfg, "Doom", "Doom II")
    assert not change.wheel_changed and not change.store_changed
    assert not _wheel_list(hs).exists()
    kinds = [kind for kind, _text in change_lines(change, removing=True)]
    assert kinds == ["=", "="]


# ─── CLIs ────────────────────────────────────────────────────────────────────


@pytest.fixture
def fav_store_file(tmp_path, monkeypatch):
    """Point load_store/save_store (bound at import) at a file of this test."""
    import spindoctor.favorites as fav
    path = tmp_path / "favorites.json"
    real_load, real_save = fav.load_store, fav.save_store
    monkeypatch.setattr(fav, "load_store", lambda p=path: real_load(p))
    monkeypatch.setattr(fav, "save_store",
                        lambda store, p=path, tmp_dir=None: real_save(store, p, tmp_dir))
    return path


def _entries(path):
    if not path.exists():
        return []
    return [(e["system"], e["rom_name"]) for e in json.loads(path.read_text())["entries"]]


def test_cli_fav_add_writes_the_wheels_list_by_default(config_home, tmp_path, fav_store_file):
    from spindoctor.cli import cli
    _cfg, hs = _config(tmp_path)
    result = CliRunner().invoke(cli, ["fav", "add", "Doom", "Doom II", "--apply"])
    assert result.exit_code == 0, result.output
    assert _wheel_list(hs).read_bytes() == b"Doom II\r\n"
    assert _entries(fav_store_file) == []
    assert "Doom wheel's favorites" in result.output
    assert "next 'fav rebuild'" in result.output


def test_cli_fav_add_wheel_favorites_and_both(config_home, tmp_path, fav_store_file):
    from spindoctor.cli import cli
    _cfg, hs = _config(tmp_path)
    result = CliRunner().invoke(cli, ["fav", "add", "MAME", "pacman", "--wheel", "favorites", "--apply"])
    assert result.exit_code == 0, result.output
    assert _entries(fav_store_file) == [("MAME", "pacman")]
    assert not _wheel_list(hs, "MAME").exists()
    result = CliRunner().invoke(cli, ["fav", "add", "Doom", "Doom II", "--wheel", "both", "--apply"])
    assert result.exit_code == 0, result.output
    assert _entries(fav_store_file) == [("MAME", "pacman"), ("Doom", "Doom II")]
    assert _wheel_list(hs).read_bytes() == b"Doom II\r\n"
    assert "Favorites wheel; run 'fav rebuild --apply'" in result.output


def test_cli_fav_add_unknown_game_fails(config_home, tmp_path, fav_store_file):
    from spindoctor.cli import cli
    _cfg, hs = _config(tmp_path)
    result = CliRunner().invoke(cli, ["fav", "add", "Doom", "Quake", "--apply"])
    assert result.exit_code == 1
    assert not _wheel_list(hs).exists()
    assert _entries(fav_store_file) == []


def test_cli_fav_remove_defaults_to_both(config_home, tmp_path, fav_store_file):
    from spindoctor.cli import cli
    _cfg, hs = _config(tmp_path)
    runner = CliRunner()
    assert runner.invoke(cli, ["fav", "add", "Doom", "Doom II", "--wheel", "both", "--apply"]).exit_code == 0
    media = hs / "Media" / "Favorites" / "Images" / "Wheel"
    media.mkdir(parents=True)
    (media / "Doom II.png").write_bytes(b"png")
    result = runner.invoke(cli, ["fav", "remove", "Doom", "Doom II", "--apply"])
    assert result.exit_code == 0, result.output
    assert _wheel_list(hs).read_bytes() == b""
    assert _entries(fav_store_file) == []
    assert not (media / "Doom II.png").exists()


def test_cli_fav_remove_favorites_only_warns(config_home, tmp_path, fav_store_file):
    from spindoctor.cli import cli
    _cfg, hs = _config(tmp_path)
    runner = CliRunner()
    runner.invoke(cli, ["fav", "add", "Doom", "Doom II", "--wheel", "both", "--apply"])
    result = runner.invoke(cli, ["fav", "remove", "Doom", "Doom II", "--wheel", "favorites", "--apply"])
    assert result.exit_code == 0, result.output
    assert _wheel_list(hs).read_bytes() == b"Doom II\r\n"
    assert "--wheel both" in result.output


def test_standalone_fav_add_and_remove(config_home, tmp_path, fav_store_file, capsys):
    from spindoctor.favorites import main
    _cfg, hs = _config(tmp_path)
    assert main(["add", "Doom", "Doom II", "--apply"]) == 0
    assert _wheel_list(hs).read_bytes() == b"Doom II\r\n"
    assert _entries(fav_store_file) == []
    assert main(["add", "Doom", "My House", "--wheel", "both", "--apply"]) == 0
    assert _entries(fav_store_file) == [("Doom", "My House")]
    assert main(["remove", "Doom", "My House", "--apply"]) == 0
    assert _wheel_list(hs).read_bytes() == b"Doom II\r\n"
    assert _entries(fav_store_file) == []
    assert main(["add", "Doom", "Quake", "--apply"]) == 1
    out = capsys.readouterr()
    assert "+ Doom :: Doom II" in out.out
    assert "isn't a game on the Doom wheel" in out.err


def test_cli_fav_add_and_remove_only_preview_without_apply(config_home, tmp_path, fav_store_file):
    """Like every other cabinet writer, fav add/remove change nothing until --apply."""
    from spindoctor.cli import cli
    _cfg, hs = _config(tmp_path)
    runner = CliRunner()
    result = runner.invoke(cli, ["fav", "add", "Doom", "Doom II", "--wheel", "both"])
    assert result.exit_code == 0, result.output
    assert "DRY RUN" in result.output
    assert "Doom wheel's favorites" in result.output
    assert not _wheel_list(hs).exists()
    assert _entries(fav_store_file) == []

    assert runner.invoke(cli, ["fav", "add", "Doom", "Doom II", "--wheel", "both", "--apply"]).exit_code == 0
    before = _wheel_list(hs).read_bytes()
    result = runner.invoke(cli, ["fav", "remove", "Doom", "Doom II"])
    assert result.exit_code == 0, result.output
    assert "DRY RUN" in result.output
    assert _wheel_list(hs).read_bytes() == before
    assert _entries(fav_store_file) == [("Doom", "Doom II")]


def test_standalone_fav_add_and_remove_only_preview_without_apply(config_home, tmp_path, fav_store_file, capsys):
    from spindoctor.favorites import main
    _cfg, hs = _config(tmp_path)
    assert main(["add", "Doom", "Doom II", "--wheel", "both"]) == 0
    assert "DRY RUN" in capsys.readouterr().out
    assert not _wheel_list(hs).exists()
    assert _entries(fav_store_file) == []
    assert main(["add", "Doom", "Doom II", "--wheel", "both", "--apply"]) == 0
    assert main(["remove", "Doom", "Doom II"]) == 0
    assert _wheel_list(hs).read_bytes() == b"Doom II\r\n"
    assert _entries(fav_store_file) == [("Doom", "Doom II")]
