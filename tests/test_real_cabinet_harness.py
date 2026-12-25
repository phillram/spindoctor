"""The real-cabinet baseline must come out the same on every machine and run."""
from tests.harness.baseline import _summarise_changes
from tests.harness.real_cabinet import normalise_change


def test_timestamps_and_same_second_counters_normalise_away():
    names = [
        "curate-2026-12-24_093001.json",
        "curate-2026-12-24_093001_2.json",
        "curate-2026-12-24_093002_7.json",
    ]
    assert {normalise_change("added", "~/.spindoctor/curation/" + n) for n in names} == {
        "added ~/.spindoctor/curation/curate-<TS>.json"}


def test_a_numbered_name_without_a_timestamp_keeps_its_number():
    assert normalise_change("modified", "Arcade/Databases/MAME/MAME_2.xml") == \
        "modified Arcade/Databases/MAME/MAME_2.xml"


def test_names_that_normalise_alike_count_once():
    changes = ["added Backups/b-<TS>/x.ini"] * 3 + ["added Backups/b-<TS>/y.ini"]
    assert _summarise_changes(changes) == ["added Backups/b-<TS>/x.ini", "added Backups/b-<TS>/y.ini"]
    many = ["added Backups/b-<TS>/Emulators/MAME/f{}.ini".format(i % 50) for i in range(120)]
    assert _summarise_changes(many) == ["added Backups/b-<TS>/Emulators/MAME/ (50 files)"]
