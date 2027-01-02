"""Play times RocketLauncher loses when a game fails to start."""
from __future__ import annotations

import hashlib
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from spindoctor import cli as cli_module
from spindoctor import health, play_time_fix, statsclear
from spindoctor.config import Config

# The lines of Lib\Statistics.ahk the fix goes between.
SCRIPT = (
    'MVersion := "1.0.5"\r\n\r\nUpdateStatistics:\r\n    TotalElapsedTimeinPause += 0\r\n'
    "    if !statisticsLoaded\r\n        gosub, LoadStatistics\r\n"
    "    ;Updating final statistics values\r\n"
    "    Final_General_Statistics_Statistic_1 := Initial_General_Statistics_Statistic_1 + 1 \r\nreturn\r\n"
).encode()


def _game(name, total, count=1):
    return (f"[{name}]\r\nNumber_of_Times_Played={count}\r\n"
            "Last_Time_Played=Friday December 25, 2026 02:19:07 PM\r\n"
            f"Average_Time_Played=0\r\nTotal_Time_Played={total}\r\n\r\n")


WII = ("[General]\r\nSystem_Total_Played_Time=\r\n\r\n[TopTen_Time_Played]\r\n1_Name=Pok\xe9\r\n\r\n"
       + _game("Metroid", 600, 19) + _game("Mario", "", 4)).encode("cp1252")


@pytest.fixture
def cabinet(tmp_path, monkeypatch):
    monkeypatch.setattr(play_time_fix, "BACKUPS_DIR", tmp_path / "backups")
    monkeypatch.setattr(play_time_fix, "_STOCK_SHA256",
                        hashlib.sha256(SCRIPT.replace(b"\r\n", b"\n")).hexdigest())
    monkeypatch.setattr(statsclear, "rocketlauncher_running", lambda: False)
    rl = tmp_path / "RocketLauncher"
    stats = rl / "Data" / "Statistics"
    for folder in (rl / "Lib", rl / "Settings", stats):
        folder.mkdir(parents=True)
    script = rl / "Lib" / "Statistics.ahk"
    script.write_bytes(SCRIPT)
    (rl / "Settings" / "RocketLauncher.ini").write_bytes(b"[Settings]\r\n")
    (stats / "Wii.ini").write_bytes(WII)
    (stats / "Global Statistics.ini").write_bytes(b"[General]\r\nTotal_Global_Played_Time=\r\n")
    config = Config(rocketlauncher_dir=str(rl))
    monkeypatch.setattr(cli_module, "_cfg", lambda: config)
    return SimpleNamespace(config=config, rl=rl, stats=stats, script=script, backups=tmp_path / "backups")


def _run(*args):
    return CliRunner().invoke(cli_module.cli, ["play-times", *args])


def _tree(folder):
    return {p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def _check(config):
    children = health.check_rocketlauncher_settings(config).children
    return next((c for c in children if c.name == "Play times"), None)


def test_a_preview_names_the_problems_and_writes_nothing(cabinet):
    before = _tree(cabinet.rl)
    result = _run()
    assert result.exit_code == 0, result.output
    assert "loses its saved play time" in result.output
    assert "Mario (Wii)" in result.output and "Metroid" not in result.output
    assert "Dry run" in result.output
    assert _tree(cabinet.rl) == before and not cabinet.backups.exists()


def test_apply_fixes_the_script_and_the_blank_times_and_keeps_the_originals(cabinet):
    before = _tree(cabinet.rl)
    result = _run("--apply")
    assert result.exit_code == 0, result.output

    script = cabinet.script.read_bytes()
    assert play_time_fix.script_state(script) == play_time_fix.FIXED
    assert b"\n" not in script.replace(b"\r\n", b"")
    # Skips before anything is read; cleans after loading, before the sums.
    order = [script.index(part) for part in (
        b"UpdateStatistics:", b"if !gameSectionStartTime", b"gosub, LoadStatistics",
        b"lowestStatistic :=", b";Updating final")]
    assert order == sorted(order)

    # Only the blank values change: names, counts and other bytes stay.
    assert (cabinet.stats / "Wii.ini").read_bytes() == (
        WII.replace(b"System_Total_Played_Time=\r", b"System_Total_Played_Time=600\r")
        .replace(b"Total_Time_Played=\r", b"Total_Time_Played=0\r"))
    assert b"Total_Global_Played_Time=600\r\n" in (cabinet.stats / "Global Statistics.ini").read_bytes()

    [backup] = cabinet.backups.iterdir()
    originals = {path.name: data for path, data in before.items() if path.name != "RocketLauncher.ini"}
    assert {p.name: p.read_bytes() for p in backup.iterdir() if p.name != play_time_fix.RECORD} == originals


def test_undo_puts_back_what_no_game_changed_since(cabinet):
    """It had a backup and no way back but copying the files by hand."""
    before = _tree(cabinet.rl)
    assert "No play time fix to undo" in _run("--undo", "--apply").output
    _run("--apply")
    fixed = _tree(cabinet.rl)
    played = cabinet.stats / "Wii.ini"
    played.write_bytes(played.read_bytes().replace(b"Total_Time_Played=600", b"Total_Time_Played=660"))
    preview = _run("--undo")
    assert "Stays, because a game was played" in preview.output and "Re-run with --apply" in preview.output
    assert cabinet.script.read_bytes() == fixed[cabinet.script.relative_to(cabinet.rl)]
    result = _run("--undo", "--apply")
    assert result.exit_code == 0 and "Put back 2 files" in result.output
    after = _tree(cabinet.rl)
    wii = played.relative_to(cabinet.rl)
    assert b"=660" in after.pop(wii) and before.pop(wii) and after == before
    assert "No play time fix to undo" in _run("--undo", "--apply").output


def test_undo_says_when_a_copy_is_gone(cabinet):
    _run("--apply")
    next(cabinet.backups.glob("*/Statistics.ahk")).unlink()
    result = _run("--undo", "--apply")
    assert result.exit_code == 1 and "Statistics.ahk" in result.output
    assert (cabinet.stats / "Wii.ini").read_bytes() == WII     # the rest came back


def test_a_second_apply_changes_nothing(cabinet):
    _run("--apply")
    before = _tree(cabinet.rl)
    result = _run("--apply")
    assert "Nothing to change" in result.output
    assert _tree(cabinet.rl) == before
    assert len(list(cabinet.backups.iterdir())) == 1


def test_a_script_of_another_version_is_left_alone(cabinet):
    other = SCRIPT.replace(b"1.0.5", b"1.0.6")
    cabinet.script.write_bytes(other)
    result = _run("--apply")
    assert "left alone" in result.output
    assert cabinet.script.read_bytes() == other
    assert b"Total_Time_Played=0" in (cabinet.stats / "Wii.ini").read_bytes()
    assert _check(cabinet.config).status == health.Status.INFO


def test_a_file_with_part_of_another_in_it_is_reported_not_changed(cabinet):
    mixed = (_game("Zelda", "280[General]") + _game("Kirby", "")).encode()
    (cabinet.stats / "N64.ini").write_bytes(mixed)
    result = _run("--apply")
    assert "N64.ini" in result.output and "backup" in result.output
    assert (cabinet.stats / "N64.ini").read_bytes() == mixed
    # The overall total would be too low without it.
    assert (cabinet.stats / "Global Statistics.ini").read_bytes().endswith(b"Played_Time=\r\n")
    found = _check(cabinet.config)
    assert found.status == health.Status.WARN and "N64.ini" in found.detail


def test_shortcut_wheels_are_not_counted_twice(cabinet):
    (cabinet.stats / "Most Played.ini").write_bytes(
        ("[General]\r\nSystem_Total_Played_Time=600\r\n\r\n" + _game("Metroid", 600)).encode())
    _run("--apply")
    assert b"Total_Global_Played_Time=600\r\n" in (cabinet.stats / "Global Statistics.ini").read_bytes()


@pytest.mark.parametrize("undo", [(), ("--undo",)])
def test_nothing_is_written_while_rocketlauncher_runs(cabinet, monkeypatch, undo):
    monkeypatch.setattr(statsclear, "rocketlauncher_running", lambda: True)
    before = _tree(cabinet.rl)
    assert _run("--apply", *undo).exit_code == 1
    assert _tree(cabinet.rl) == before


def test_a_file_changed_since_the_plan_stops_everything(cabinet):
    plan = play_time_fix.plan(cabinet.rl)
    (cabinet.stats / "Wii.ini").write_bytes(WII + b"\r\n")
    before = _tree(cabinet.rl)
    with pytest.raises(OSError, match="changed since"):
        play_time_fix.apply(plan)
    assert _tree(cabinet.rl) == before


def test_doctor_warns_until_it_is_fixed(cabinet):
    found = _check(cabinet.config)
    assert found.status == health.Status.WARN
    assert "Mario (Wii)" in found.detail and "play-times --apply" in found.fix
    _run("--apply")
    assert _check(cabinet.config).status == health.Status.OK
    cabinet.script.unlink()
    assert _check(cabinet.config) is None
