"""``read_games``: a wheel's games for a caller that won't save them, loaded
once for a whole report inside ``games_kept``."""
from __future__ import annotations

import os

import pytest

from spindoctor import database, health
from spindoctor.config import Config
from spindoctor.database import games_kept, load_database, read_games

ALPHA = "<menu><game name=\"Alpha\"><year>1990</year></game><!-- <game name=\"Old\"></game> --></menu>"


@pytest.fixture
def wheel(tmp_path):
    path = tmp_path / "hs" / "Databases" / "NES" / "NES.xml"
    path.parent.mkdir(parents=True)
    path.write_text(ALPHA, encoding="utf-8")
    return path


@pytest.fixture
def loads(monkeypatch):
    """The wheel of each database loaded."""
    asked = []
    monkeypatch.setattr(database, "load_database", lambda system, folder: asked.append(system) or load_database(system, folder))
    return asked


def _read(wheel):
    return read_games("NES", wheel.parent.parent)


def test_the_same_games_as_load_database(wheel):
    db = load_database("NES", wheel.parent.parent)
    for _ in range(2):
        with games_kept():
            found = _read(wheel)
            assert list(found.games) == list(db.games()) == ["Alpha"]
            assert found.games["Alpha"].year == "1990" and found.commented_out == db.commented_out_names()
    assert _read(wheel).games == db.games()


def test_loaded_once_inside_games_kept_and_each_time_outside(wheel, loads):
    with games_kept():
        assert _read(wheel) is _read(wheel)
    assert loads == ["NES"]
    with games_kept():                  # nothing is carried over
        _read(wheel)
    _read(wheel)
    _read(wheel)
    assert loads == ["NES"] * 4


def test_an_edit_that_keeps_the_size_and_date_is_seen(wheel, loads):
    with games_kept():
        before = wheel.stat()
        assert list(_read(wheel).games) == ["Alpha"]
        wheel.write_text(ALPHA.replace("Alpha", "Bravo"), encoding="utf-8")
        os.utime(wheel, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert wheel.stat().st_size == before.st_size
        assert list(_read(wheel).games) == ["Bravo"]
    assert len(loads) == 2


def test_a_damaged_or_deleted_database_is_not_answered_from_before(wheel):
    with games_kept():
        assert list(_read(wheel).games) == ["Alpha"]
        wheel.write_text("<menu><game", encoding="utf-8")
        for _ in range(2):
            with pytest.raises(ValueError):
                _read(wheel)
        wheel.unlink()
        assert _read(wheel).games == load_database("NES", wheel.parent.parent).games() == {}


def test_doctor_loads_each_database_once(wheel, loads, tmp_path):
    for system in ("SNES", "PC Games"):
        other = tmp_path / "hs" / "Databases" / system / f"{system}.xml"
        other.parent.mkdir()
        other.write_text(ALPHA.replace("Alpha", system), encoding="utf-8")
    for system in ("NES", "SNES", "PC Games"):
        (tmp_path / "roms" / system).mkdir(parents=True)
    health.run_health_checks(Config(roms_dir=str(tmp_path / "roms"), hyperspin_dir=str(tmp_path / "hs")))
    assert sorted(loads) == ["NES", "PC Games", "SNES"]
