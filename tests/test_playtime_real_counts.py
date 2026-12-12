"""Play counts: RocketLauncher saves ``Number_of_Times_Played`` two low.

RocketLauncher's ``Lib\\Statistics.ahk`` reads a game's old count with
``RIni_GetKeyValue(..., "0")``.  For a section that isn't there yet (a game's
first launch) RIni answers -2, its "no such section" code, and the launch adds
1.  So one play is saved as -1, two as 0, n as n - 2, and
``Average_Time_Played`` (total / that count) comes out negative, blank or too
high.  ``stats-report``, its exports and ``recent list`` show real plays.
"""
from __future__ import annotations

import csv
import json
import re

from click.testing import CliRunner

from spindoctor.config import Config, save_config
from spindoctor.playtime import (
    aggregate_by_system, export_csv, export_json, load_all_playtime,
    top_games, total_sessions,
)
from spindoctor.recent import collect_play_records


_LAST = "Friday December 11, 2026 08:18:02 PM"


def _rl_tables() -> list[str]:
    """The sections RocketLauncher writes above the games (empty slots = -3)."""
    lines = ["[General]", "System_Total_Played_Time=54100", ""]
    for section, key in (
        ("TopTen_Time_Played", "Time_Played"),
        ("TopTen_Times_Played", "Times_Played"),
        ("Top_Ten_Average_Time_Played", "Time_Played"),
    ):
        lines.append(f"[{section}]")
        for i in range(1, 11):
            lines += [f"{i}_Name=", f"{i}_Description=", f"{i}_{key}=-3"]
        lines.append("")
    return lines


def _write_rl_stats(path, games) -> None:
    """*games*: (name, count, average, total) as RocketLauncher saved them."""
    lines = _rl_tables()
    for name, count, avg, total in games:
        lines += [
            f"[{name}]",
            f"Number_of_Times_Played={count}",
            f"Last_Time_Played={_LAST}",
            f"Average_Time_Played={avg}",
            f"Total_Time_Played={total}",
            "",
        ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes("\r\n".join(lines).encode("utf-8"))


def _write_plain_stats(path, games) -> None:
    """*games*: (name, count, total) in one of the two older layouts."""
    lines = []
    for name, count, total in games:
        lines += [
            f"[{name}]",
            f"Number_of_Times_Played={count}",
            f"Total_Time_Played={total}",
            "Last_Played=2026-04-01 12:00:00",
            "",
        ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")


# One play: -1 and an average of minus the total.  Two plays: 0 and a blank
# average (RocketLauncher divided by zero).  37 plays: 35, total / 35.
_GUN = ("area51", -1, -16, 16)
_TWICE = ("UFO 50", 0, "", 100)
_MANY = ("Metroid Prime (USA)", 35, 1244, 43541)


def _cfg(tmp_path, **extra) -> Config:
    cfg = Config(rocketlauncher_dir=str(tmp_path / "rl"), **extra)
    save_config(cfg)
    return cfg


def _data(tmp_path, system):
    return tmp_path / "rl" / "Data" / "Statistics" / f"{system}.ini"


def test_real_play_count_adds_two():
    from spindoctor.playtime import RL_STORED_COUNT_OFFSET, real_play_count

    assert RL_STORED_COUNT_OFFSET == 2
    assert [real_play_count(n) for n in (-1, 0, 1, 35)] == [1, 2, 3, 37]
    assert real_play_count(-3) == 0


def test_one_play_is_one_session_with_its_own_time(config_home, tmp_path):
    _write_rl_stats(_data(tmp_path, "Gun Games"), [_GUN])
    rows = load_all_playtime(_cfg(tmp_path))
    assert [(r.game, r.times_played, r.average_seconds, r.total_seconds)
            for r in rows] == [("area51", 1, 16, 16)]


def test_two_and_many_plays_with_averages_from_real_counts(config_home, tmp_path):
    _write_rl_stats(_data(tmp_path, "Mixed"), [_TWICE, _MANY])
    by_game = {r.game: r for r in load_all_playtime(_cfg(tmp_path))}
    assert by_game["UFO 50"].times_played == 2
    assert by_game["UFO 50"].average_seconds == 50
    assert by_game["Metroid Prime (USA)"].times_played == 37
    assert by_game["Metroid Prime (USA)"].average_seconds == 43541 // 37


def test_rocketlauncher_tables_are_not_read_as_games(config_home, tmp_path):
    _write_rl_stats(_data(tmp_path, "Gun Games"), [_GUN])
    rows = load_all_playtime(_cfg(tmp_path))
    assert [r.game for r in rows] == ["area51"]


def test_session_totals_add_up_real_plays(config_home, tmp_path):
    _write_rl_stats(_data(tmp_path, "Gun Games"), [_GUN, _MANY])
    rows = load_all_playtime(_cfg(tmp_path))
    assert total_sessions(rows) == 38
    (summary,) = aggregate_by_system(rows)
    assert summary.times_played == 38
    assert summary.unique_games_played == 2


def test_older_layouts_are_read_as_saved(config_home, tmp_path):
    rl = tmp_path / "rl"
    _write_plain_stats(rl / "Settings" / "Global Statistics" / "MAME.ini",
                       [("sf2", 4, 400)])
    _write_plain_stats(rl / "Settings" / "SNES" / "Statistics.ini",
                       [("Tetris", 3, 300)])
    by_game = {r.game: r for r in load_all_playtime(_cfg(tmp_path))}
    assert by_game["sf2"].times_played == 4
    assert by_game["Tetris"].times_played == 3


def test_a_game_without_a_count_gets_none_added(config_home, tmp_path):
    path = _data(tmp_path, "NES")
    path.parent.mkdir(parents=True)
    path.write_text(
        f"[Zelda]\nLast_Time_Played={_LAST}\nTotal_Time_Played=90\n",
        encoding="utf-8",
    )
    (row,) = load_all_playtime(_cfg(tmp_path))
    assert row.times_played == 0


def test_exports_match_the_screen(config_home, tmp_path):
    _write_rl_stats(_data(tmp_path, "Gun Games"), [_GUN, _MANY])
    rows = load_all_playtime(_cfg(tmp_path))

    with export_csv(rows, tmp_path / "out.csv").open(encoding="utf-8") as fh:
        by_game = {r["game"]: r for r in csv.DictReader(fh)}
    assert by_game["area51"]["times_played"] == "1"
    assert by_game["area51"]["average_seconds"] == "16"
    assert by_game["Metroid Prime (USA)"]["times_played"] == "37"

    payload = json.loads(
        export_json(rows, tmp_path / "out.json").read_text(encoding="utf-8"))
    assert payload["totals"]["total_sessions"] == 38
    assert payload["per_system"][0]["times_played"] == 38
    assert {s["game"]: s["times_played"] for s in payload["stats"]} == {
        "area51": 1, "Metroid Prime (USA)": 37,
    }


def test_most_played_tie_break_uses_real_counts(config_home, tmp_path):
    rl = tmp_path / "rl"
    # Same total time: the older-layout game was played once, the
    # RocketLauncher one twice (saved as 0), so it ranks first.
    _write_plain_stats(rl / "Settings" / "Global Statistics" / "MAME.ini",
                       [("galaga", 1, 100)])
    _write_rl_stats(_data(tmp_path, "Mixed"), [_TWICE])
    top = top_games(load_all_playtime(_cfg(tmp_path)), n=2)
    assert [s.game for s in top] == ["UFO 50", "galaga"]


def test_global_statistics_fallback_counts_are_real(config_home, tmp_path):
    path = tmp_path / "rl" / "Data" / "Statistics" / "Global Statistics.ini"
    path.parent.mkdir(parents=True)
    path.write_text(
        "[TopTen_Times_Played]\n"
        "1_System=MAME\n1_Name=sf2\n1_Description=sf2\n1_Times_Played=-1\n"
        "2_System=\n2_Name=\n2_Description=\n2_Times_Played=-3\n",
        encoding="utf-8",
    )
    (row,) = load_all_playtime(_cfg(tmp_path))
    assert (row.game, row.times_played) == ("sf2", 1)


def test_recent_list_counts_are_real(config_home, tmp_path):
    _write_rl_stats(_data(tmp_path, "Gun Games"), [_GUN, _MANY])
    _write_plain_stats(
        tmp_path / "rl" / "Settings" / "Global Statistics" / "MAME.ini",
        [("sf2", 4, 400)],
    )
    counts = {r.rom_name: r.play_count
              for r in collect_play_records(_cfg(tmp_path))}
    assert counts == {"area51": 1, "Metroid Prime (USA)": 37, "sf2": 4}


def _cli_cfg(tmp_path) -> None:
    roms = tmp_path / "roms"
    hs = tmp_path / "hs"
    roms.mkdir()
    hs.mkdir()
    _cfg(tmp_path, roms_dir=str(roms), hyperspin_dir=str(hs))


def _row_cells(output: str, game: str) -> list[str]:
    for line in output.splitlines():
        if game in line:
            return [c.strip() for c in re.split(r"[│|]", line) if c.strip()]
    raise AssertionError(f"{game!r} not in output:\n{output}")


def test_stats_report_system_view_shows_real_sessions(config_home, tmp_path):
    from spindoctor.cli import cli

    _cli_cfg(tmp_path)
    _write_rl_stats(_data(tmp_path, "Gun Games"), [_GUN])
    result = CliRunner().invoke(cli, ["stats-report", "--system", "Gun Games"])
    assert result.exit_code == 0, result.output
    assert "across 1 session(s)" in result.output
    # Game │ Total │ Sessions │ Avg │ Last played
    assert _row_cells(result.output, "area51")[:4] == ["area51", "16s", "1", "16s"]


def test_stats_report_summary_and_by_system_show_real_sessions(config_home, tmp_path):
    from spindoctor.cli import cli

    _cli_cfg(tmp_path)
    _write_rl_stats(_data(tmp_path, "Gun Games"), [_GUN, _MANY])
    runner = CliRunner()

    result = runner.invoke(cli, ["stats-report"])
    assert result.exit_code == 0, result.output
    assert re.search(r"Sessions:\S*\s+38\b", result.output), result.output
    assert _row_cells(result.output, "area51")[-1] == "1"

    result = runner.invoke(cli, ["stats-report", "--by-system"])
    assert result.exit_code == 0, result.output
    # System │ Total │ Games │ Sessions
    assert _row_cells(result.output, "Gun Games")[-1] == "38"
