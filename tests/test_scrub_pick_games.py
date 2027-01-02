"""``scrub --stats`` with --system / --game / --keep-game: edit the play
statistics of picked wheels or games instead of deleting every file."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from spindoctor import statsclear
from spindoctor.cli import cli
from spindoctor.statsclear import StatsSelection, apply_stats_clear, plan_stats_clear

CRLF = "\r\n"


# ─── fixtures ─────────────────────────────────────────────────────────────────


def _game(name, times, total, when="Monday January 5, 2026 08:00:00 PM"):
    return [
        f"[{name}]",
        f"Number_of_Times_Played={times}",
        f"Last_Time_Played={when}",
        f"Average_Time_Played={total // max(times + 2, 1)}",
        f"Total_Time_Played={total}",
        "",
    ]


def _table(section, value_key, rows):
    out = [f"[{section}]"]
    for i in range(1, 11):
        name, desc, value = rows[i - 1] if i <= len(rows) else ("", "", -3)
        out += [f"{i}_Name={name}", f"{i}_Description={desc}", f"{i}_{value_key}={value}"]
    return out + [""]


def _wheel_text(total, games, top_time, top_times, top_avg):
    lines = ["[General]", f"System_Total_Played_Time={total}", ""]
    lines += _game(*games[0])
    lines += _table("TopTen_Time_Played", "Time_Played", top_time)
    lines += _table("TopTen_Times_Played", "Times_Played", top_times)
    lines += _table("Top_Ten_Average_Time_Played", "Time_Played", top_avg)
    for g in games[1:]:
        lines += _game(*g)
    return CRLF.join(lines).rstrip(CRLF)


def _rl(tmp_path) -> Path:
    """A RocketLauncher folder: MAME (three games), SNES (one game), Global."""
    rl = tmp_path / "rl"
    stats = rl / "Data" / "Statistics"
    stats.mkdir(parents=True)
    mame = _wheel_text(
        3700,
        [
            ("sf2", 10, 3000, "Friday January 2, 2026 09:00:00 PM"),
            ("pacman", 3, 600, "Saturday January 3, 2026 09:00:00 PM"),
            ("galaga", 1, 100, "Sunday January 4, 2026 09:00:00 PM"),
        ],
        [("sf2", "sf2", 3000), ("pacman", "pacman", 600), ("galaga", "galaga", 100)],
        [("sf2", "sf2", 10), ("pacman", "pacman", 3), ("galaga", "galaga", 1)],
        [("sf2", "sf2", 250), ("pacman", "pacman", 120), ("galaga", "galaga", 33)],
    )
    snes = _wheel_text(
        900,
        [("Super Metroid (USA)", 4, 900, "Monday January 5, 2026 09:00:00 PM")],
        [("Super Metroid", "Super Metroid (USA)", 900)],
        [("Super Metroid", "Super Metroid (USA)", 4)],
        [("Super Metroid", "Super Metroid (USA)", 150)],
    )
    (stats / "MAME.ini").write_bytes(mame.encode("cp1252"))
    (stats / "Super Nintendo Entertainment System.ini").write_bytes(snes.encode("cp1252"))
    glob = [
        "[General]", "Total_Global_Played_Time=", "",
        "[Last_Played_Games]",
        "1_System=Super Nintendo Entertainment System", "1_Name=Super Metroid",
        "1_Description=Super Metroid (USA)", "1_Date=Monday January 5, 2026 09:00:00 PM",
        "2_System=MAME", "2_Name=galaga", "2_Description=galaga",
        "2_Date=Sunday January 4, 2026 09:00:00 PM",
        "3_System=MAME", "3_Name=pacman", "3_Description=pacman",
        "3_Date=Saturday January 3, 2026 09:00:00 PM",
    ]
    for i in range(4, 11):
        glob += [f"{i}_System=", f"{i}_Name=", f"{i}_Description=", f"{i}_Date="]
    glob += ["", "[TopTen_System_Most_Played]",
             "1_Name=MAME", "1_Time_Played=3700",
             "2_Name=Super Nintendo Entertainment System", "2_Time_Played=900"]
    for i in range(3, 11):
        glob += [f"{i}_Name=", f"{i}_Time_Played="]
    glob += ["", "[TopTen_Time_Played]"]
    rows = [("MAME", "sf2", 3000), ("Super Nintendo Entertainment System", "Super Metroid (USA)", 900),
            ("MAME", "pacman", 600), ("MAME", "galaga", 100)]
    for i in range(1, 11):
        s, d, v = rows[i - 1] if i <= len(rows) else ("", "", -3)
        name = d.split("(")[0].strip()
        glob += [f"{i}_System={s}", f"{i}_Name={name}", f"{i}_Description={d}", f"{i}_Time_Played={v}"]
    (stats / "Global Statistics.ini").write_bytes(CRLF.join(glob).encode("cp1252"))
    return rl


def _read(rl, name) -> str:
    return (rl / "Data" / "Statistics" / f"{name}.ini").read_bytes().decode("cp1252")


def _section(text, name):
    lines = text.split(CRLF)
    start = lines.index(f"[{name}]")
    out = []
    for line in lines[start + 1:]:
        if line.startswith("["):
            break
        out.append(line)
    return out


def _cfg(tmp_path, monkeypatch, rl):
    cfg = tmp_path / ".spindoctor" / "config.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps({"rocketlauncher_dir": str(rl), "hyperspin_dir": str(tmp_path / "hs")}),
                   encoding="utf-8")
    monkeypatch.setattr("spindoctor.config.CONFIG_FILE", cfg)
    monkeypatch.setattr("spindoctor.favorites.FAVORITES_FILE", tmp_path / "nope.json")
    monkeypatch.setattr(statsclear, "rocketlauncher_running", lambda: False)


def _flat(result) -> str:
    return result.output.replace("\n", "")


# ─── planning ─────────────────────────────────────────────────────────────────


def test_clear_one_game_rebuilds_wheel_total_and_top_tens(tmp_path):
    rl = _rl(tmp_path)
    plan = plan_stats_clear(rl, StatsSelection(games=("sf2",)))
    assert [(g.system, g.game, g.seconds) for g in plan.cleared] == [("MAME", "sf2", 3000)]
    assert apply_stats_clear(plan) == []

    mame = _read(rl, "MAME")
    assert "[sf2]" not in mame
    assert "System_Total_Played_Time=700" in mame
    top = _section(mame, "TopTen_Time_Played")
    assert top[:6] == ["1_Name=pacman", "1_Description=pacman", "1_Time_Played=600",
                       "2_Name=galaga", "2_Description=galaga", "2_Time_Played=100"]
    assert top[6:9] == ["3_Name=", "3_Description=", "3_Time_Played=-3"]
    assert len([x for x in top if x]) == 30  # still ten slots
    # The other wheel is untouched, byte for byte.
    assert plan_stats_clear(rl, StatsSelection(games=("sf2",))).changes == []


def test_untouched_lines_stay_byte_for_byte(tmp_path):
    rl = _rl(tmp_path)
    path = rl / "Data" / "Statistics" / "MAME.ini"
    before = path.read_bytes()
    apply_stats_clear(plan_stats_clear(rl, StatsSelection(games=("galaga",))))
    after = path.read_bytes()
    # Everything up to the tables (General apart) and the games left are the same bytes.
    assert b"[sf2]\r\nNumber_of_Times_Played=10\r\n" in after
    assert after.count(b"\r\n") <= before.count(b"\r\n")
    assert b"\n" not in after.replace(b"\r\n", b"")
    assert not after.endswith(b"\r\n")  # RocketLauncher's files end without a newline


def test_keep_game_clears_everything_else_and_global_follows(tmp_path):
    rl = _rl(tmp_path)
    plan = plan_stats_clear(rl, StatsSelection(keep_games=("Super Metroid*",)))
    assert sorted(g.game for g in plan.cleared) == ["galaga", "pacman", "sf2"]
    assert plan.kept == [("Super Nintendo Entertainment System", "Super Metroid (USA)")]
    assert apply_stats_clear(plan) == []

    mame = _read(rl, "MAME")
    assert "System_Total_Played_Time=0" in mame
    assert _section(mame, "TopTen_Times_Played")[:3] == ["1_Name=", "1_Description=", "1_Times_Played=-3"]
    assert _read(rl, "Super Nintendo Entertainment System").count("[Super Metroid (USA)]") == 1

    glob = _read(rl, "Global Statistics")
    last = _section(glob, "Last_Played_Games")
    assert last[:4] == ["1_System=Super Nintendo Entertainment System", "1_Name=Super Metroid",
                        "1_Description=Super Metroid (USA)", "1_Date=Monday January 5, 2026 09:00:00 PM"]
    assert last[4:8] == ["2_System=", "2_Name=", "2_Description=", "2_Date="]
    wheels = _section(glob, "TopTen_System_Most_Played")
    assert wheels[:4] == ["1_Name=Super Nintendo Entertainment System", "1_Time_Played=900",
                          "2_Name=", "2_Time_Played="]
    top = _section(glob, "TopTen_Time_Played")
    assert top[:4] == ["1_System=Super Nintendo Entertainment System", "1_Name=Super Metroid",
                       "1_Description=Super Metroid (USA)", "1_Time_Played=900"]
    assert top[4] == "2_System="


def test_global_last_played_is_topped_up_with_older_launches(tmp_path):
    rl = _rl(tmp_path)
    apply_stats_clear(plan_stats_clear(rl, StatsSelection(games=("galaga",))))
    last = _section(_read(rl, "Global Statistics"), "Last_Played_Games")
    systems_names = [(last[i][9:], last[i + 2][14:]) for i in range(0, 16, 4)]
    # galaga gone; sf2's older launch (Jan 2) fills in after pacman (Jan 3).
    assert systems_names == [
        ("Super Nintendo Entertainment System", "Super Metroid (USA)"),
        ("MAME", "pacman"),
        ("MAME", "sf2"),
        ("", ""),
    ]


def test_global_last_played_isnt_topped_up_past_a_date_that_cant_be_read(tmp_path):
    rl = _rl(tmp_path)
    path = rl / "Data" / "Statistics" / "Global Statistics.ini"
    unread = "05/01/2026 21:00:00"
    path.write_bytes(path.read_bytes().replace(b"Sunday January 4, 2026 09:00:00 PM", unread.encode()))
    assert apply_stats_clear(plan_stats_clear(rl, StatsSelection(games=("pacman",)))) == []
    last = _section(_read(rl, "Global Statistics"), "Last_Played_Games")
    # sf2 is left and played before, but not surely before the one that can't be read.
    assert [line for line in last if "_Description=" in line][:3] == [
        "1_Description=Super Metroid (USA)", "2_Description=galaga", "3_Description="]
    assert f"2_Date={unread}" in last


def test_system_picks_a_wheel_and_wildcards_match(tmp_path):
    rl = _rl(tmp_path)
    plan = plan_stats_clear(rl, StatsSelection(systems=("super nintendo*",)))
    assert [g.game for g in plan.cleared] == ["Super Metroid (USA)"]
    assert plan.unmatched_systems == []
    plan = plan_stats_clear(rl, StatsSelection(systems=("MAME",), games=("p?cman", "nope")))
    assert [g.game for g in plan.cleared] == ["pacman"]
    assert plan.unmatched_games == ["nope"]
    assert plan_stats_clear(rl, StatsSelection(systems=("Atari*",))).unmatched_systems == ["Atari*"]


def test_brackets_in_names_are_literal_and_rocketlaunchers_short_header_matches(tmp_path):
    rl = tmp_path / "rl"
    stats = rl / "Data" / "Statistics"
    stats.mkdir(parents=True)
    # RocketLauncher writes "Game (U) [!]" under the header "[Game (U) [!]".
    text = _wheel_text(
        30,
        [("Saga (U) [!", 1, 10), ("Saga (U) [a1]", 1, 20)],
        [("Saga", "Saga (U) [a1]", 20), ("Saga", "Saga (U) [!]", 10)],
        [("Saga", "Saga (U) [!]", 1), ("Saga", "Saga (U) [a1]", 1)],
        [("Saga", "Saga (U) [a1]", 6), ("Saga", "Saga (U) [!]", 3)],
    )
    (stats / "SNES Hacks.ini").write_bytes(text.encode("cp1252"))
    plan = plan_stats_clear(rl, StatsSelection(games=("Saga (U) [!]",)))
    assert [g.game for g in plan.cleared] == ["Saga (U) [!]"]
    apply_stats_clear(plan)
    out = _read(rl, "SNES Hacks")
    assert "[Saga (U) [!]" not in out.split(CRLF)
    assert "[Saga (U) [a1]]" in out.split(CRLF)
    assert "Saga (U) [!]" not in out
    assert "System_Total_Played_Time=20" in out


def test_stale_table_entries_of_a_changed_wheel_go(tmp_path):
    rl = _rl(tmp_path)
    path = rl / "Data" / "Statistics" / "MAME.ini"
    text = path.read_bytes().decode("cp1252").replace(
        "4_Name=\r\n4_Description=\r\n4_Time_Played=-3",
        "4_Name=dkong\r\n4_Description=dkong\r\n4_Time_Played=50", 1,
    )
    path.write_bytes(text.encode("cp1252"))
    apply_stats_clear(plan_stats_clear(rl, StatsSelection(games=("galaga",))))
    assert "dkong" not in _read(rl, "MAME")  # no [dkong] statistics in the file


def test_rocketlauncher_error_codes_in_tables_count_as_empty(tmp_path):
    rl = _rl(tmp_path)
    path = rl / "Data" / "Statistics" / "MAME.ini"
    text = path.read_bytes().decode("cp1252").replace(
        "4_Name=\r\n4_Description=\r\n4_Times_Played=-3",
        "4_Name=-2\r\n4_Description=-2\r\n4_Times_Played=-2", 1,
    )
    path.write_bytes(text.encode("cp1252"))
    apply_stats_clear(plan_stats_clear(rl, StatsSelection(games=("galaga",))))
    assert "=-2" not in _read(rl, "MAME")


def test_second_run_changes_nothing(tmp_path):
    rl = _rl(tmp_path)
    sel = StatsSelection(keep_games=("sf2",))
    apply_stats_clear(plan_stats_clear(rl, sel))
    assert plan_stats_clear(rl, sel).changes == []


def test_apply_writes_nothing_when_a_file_moved_since_the_plan(tmp_path):
    rl = _rl(tmp_path)
    plan = plan_stats_clear(rl, StatsSelection(games=("sf2",)))
    snes = rl / "Data" / "Statistics" / "MAME.ini"
    snes.write_bytes(snes.read_bytes() + b"\r\n")  # RocketLauncher saved a game meanwhile
    glob_before = (rl / "Data" / "Statistics" / "Global Statistics.ini").read_bytes()
    errors = apply_stats_clear(plan)
    assert errors and "changed since it was read" in errors[0]
    assert (rl / "Data" / "Statistics" / "Global Statistics.ini").read_bytes() == glob_before


def test_utf8_bom_file_keeps_its_bom(tmp_path):
    rl = _rl(tmp_path)
    path = rl / "Data" / "Statistics" / "MAME.ini"
    path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
    apply_stats_clear(plan_stats_clear(rl, StatsSelection(games=("sf2",))))
    out = path.read_bytes()
    assert out.startswith(b"\xef\xbb\xbf[General]")
    assert b"System_Total_Played_Time=700" in out


# ─── CLI ──────────────────────────────────────────────────────────────────────


def test_cli_dry_run_lists_and_writes_nothing(tmp_path, monkeypatch):
    rl = _rl(tmp_path)
    _cfg(tmp_path, monkeypatch, rl)
    before = {p.name: p.read_bytes() for p in (rl / "Data" / "Statistics").iterdir()}
    result = CliRunner().invoke(cli, ["scrub", "--stats", "--keep-game", "Super Metroid (USA)"])
    assert result.exit_code == 0, result.output
    flat = _flat(result)
    assert "Would clear 3 games" in flat
    assert "Kept:" in flat and "Super Metroid (USA)" in flat
    assert "recent rebuild" in flat
    assert {p.name: p.read_bytes() for p in (rl / "Data" / "Statistics").iterdir()} == before


def test_cli_apply_edits_and_backs_up_only_changed_files(tmp_path, monkeypatch):
    rl = _rl(tmp_path)
    _cfg(tmp_path, monkeypatch, rl)
    snes_before = _read(rl, "Super Nintendo Entertainment System")
    mame_before = (rl / "Data" / "Statistics" / "MAME.ini").read_bytes()
    backups = tmp_path / "backups"
    result = CliRunner().invoke(
        cli, ["scrub", "--stats", "--system", "MAME", "--game", "sf2",
              "--backup-dir", str(backups), "--apply"],
    )
    assert result.exit_code == 0, result.output
    assert "Cleared 1 game" in _flat(result)
    assert "[sf2]" not in _read(rl, "MAME")
    assert _read(rl, "Super Nintendo Entertainment System") == snes_before
    # Every stats file still exists: nothing deleted.
    assert len(list((rl / "Data" / "Statistics").iterdir())) == 3

    folder = next(backups.iterdir())
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    names = sorted(Path(f["original"]).name for f in manifest["files"])
    assert names == ["Global Statistics.ini", "MAME.ini"]

    restored = CliRunner().invoke(cli, ["scrub-restore", str(folder), "--apply"])
    assert restored.exit_code == 0, restored.output
    assert (rl / "Data" / "Statistics" / "MAME.ini").read_bytes() == mame_before


def test_cli_apply_refuses_while_rocketlauncher_runs(tmp_path, monkeypatch):
    rl = _rl(tmp_path)
    _cfg(tmp_path, monkeypatch, rl)
    monkeypatch.setattr(statsclear, "rocketlauncher_running", lambda: True)
    before = (rl / "Data" / "Statistics" / "MAME.ini").read_bytes()
    result = CliRunner().invoke(cli, ["scrub", "--stats", "--game", "sf2", "--apply"])
    assert result.exit_code == 1
    assert "RocketLauncher is running" in _flat(result)
    assert (rl / "Data" / "Statistics" / "MAME.ini").read_bytes() == before


def test_cli_apply_refuses_during_a_test_run(tmp_path, monkeypatch):
    from spindoctor import _testrun

    rl = _rl(tmp_path)
    _cfg(tmp_path, monkeypatch, rl)

    def refuse(what):
        raise _testrun.ActiveRunError(f"a launch test is running; can't {what} now.")

    monkeypatch.setattr(_testrun, "refuse_during_test_run", refuse)
    result = CliRunner().invoke(cli, ["scrub", "--stats", "--game", "sf2", "--apply"])
    assert result.exit_code == 1
    assert "launch test is running" in _flat(result)
    assert "[sf2]" in _read(rl, "MAME")


def test_cli_apply_refuses_a_keep_name_that_matches_nothing(tmp_path, monkeypatch):
    rl = _rl(tmp_path)
    _cfg(tmp_path, monkeypatch, rl)
    result = CliRunner().invoke(cli, ["scrub", "--stats", "--keep-game", "Super Metriod", "--apply"])
    assert result.exit_code == 1
    assert "matches no game" in _flat(result)
    assert "[Super Metroid (USA)]" in _read(rl, "Super Nintendo Entertainment System")
    assert "[sf2]" in _read(rl, "MAME")


def test_cli_picks_cannot_be_combined_with_favorites(tmp_path, monkeypatch):
    rl = _rl(tmp_path)
    _cfg(tmp_path, monkeypatch, rl)
    result = CliRunner().invoke(cli, ["scrub", "--favorites", "--game", "sf2"])
    assert result.exit_code == 2
    assert "separate run" in result.output


def test_cli_game_alone_implies_stats_and_leaves_favorites(tmp_path, monkeypatch):
    rl = _rl(tmp_path)
    _cfg(tmp_path, monkeypatch, rl)
    fav = tmp_path / "favorites.json"
    fav.write_text('{"entries": [{"system": "MAME", "game": "sf2"}]}', encoding="utf-8")
    monkeypatch.setattr("spindoctor.favorites.FAVORITES_FILE", fav)
    result = CliRunner().invoke(cli, ["scrub", "--game", "sf2", "--apply"])
    assert result.exit_code == 0, result.output
    assert fav.exists()
    assert "Favorites" not in _flat(result).split("Statistics:")[0].replace("DRY RUN", "")


# ─── GUI ──────────────────────────────────────────────────────────────────────


class _Value:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


@pytest.fixture
def scrub_app(monkeypatch):
    gui = pytest.importorskip("spindoctor.gui")
    app = object.__new__(gui._SpinDoctorGUI)
    app._scrub_favorites_var = _Value(False)
    app._scrub_stats_var = _Value(True)
    app._scrub_hs_favorites_var = _Value(False)
    app._scrub_backup_var = _Value("")
    app._scrub_stats_mode_var = _Value(gui._SCRUB_STATS_MODES[0])
    app._scrub_games_var = _Value("")
    app._scrub_wheels_var = _Value("")
    app._global_apply_var = _Value(False)
    app.ran = []
    app.flashed = []
    app.asked = []
    monkeypatch.setattr(app, "_run_cli", lambda binary, args: app.ran.append(args), raising=False)
    monkeypatch.setattr(app, "_flash_validation", lambda msg: app.flashed.append(msg), raising=False)
    monkeypatch.setattr(app, "_append_output", lambda msg: app.flashed.append(msg), raising=False)

    def ask(title, message):
        app.asked.append(message)
        return True

    from types import SimpleNamespace

    app.messagebox = SimpleNamespace(askyesno=ask)
    app.modes = gui._SCRUB_STATS_MODES
    return app


def test_gui_keep_games_on_picked_wheels(scrub_app):
    app = scrub_app
    app._scrub_stats_mode_var.set(app.modes[2])
    app._scrub_games_var.set("Metroid Prime* | UFO 50")
    app._scrub_wheels_var.set("Nintendo Gamecube|PC Games")
    app._run_scrub()
    assert app.ran == [["scrub", "--stats", "--system", "Nintendo Gamecube", "--system", "PC Games",
                        "--keep-game", "Metroid Prime*", "--keep-game", "UFO 50"]]


def test_gui_only_these_games_with_backup_and_apply_confirms(scrub_app):
    app = scrub_app
    app._scrub_stats_mode_var.set(app.modes[1])
    app._scrub_games_var.set("sf2")
    app._scrub_backup_var.set("C:/backups")
    app._global_apply_var.set(True)
    app._run_scrub()
    assert app.ran == [["scrub", "--stats", "--game", "sf2", "--backup-dir", "C:/backups", "--apply"]]
    assert len(app.asked) == 1
    assert "these games: sf2" in app.asked[0] and "every wheel" in app.asked[0]


def test_gui_wheels_alone_clear_every_game_there(scrub_app):
    app = scrub_app
    app._scrub_wheels_var.set("MAME")
    app._run_scrub()
    assert app.ran == [["scrub", "--stats", "--system", "MAME"]]


def test_gui_needs_names_for_a_game_mode(scrub_app):
    app = scrub_app
    app._scrub_stats_mode_var.set(app.modes[1])
    app._run_scrub()
    assert app.ran == [] and app.flashed


def test_gui_game_names_need_a_game_mode(scrub_app):
    app = scrub_app
    app._scrub_games_var.set("sf2")
    app._run_scrub()
    assert app.ran == [] and app.flashed


@pytest.mark.parametrize("apply_", [False, True])
def test_gui_picks_leave_the_favorites_checked_by_default(scrub_app, apply_):
    """The run was refused until Favorites, which starts out checked, was unchecked."""
    app = scrub_app
    app._scrub_favorites_var.set(True)
    app._scrub_stats_mode_var.set(app.modes[1])
    app._scrub_games_var.set("sf2")
    app._global_apply_var.set(apply_)
    app._run_scrub()
    assert app.ran == [["scrub", "--stats", "--game", "sf2"] + ["--apply"] * apply_]
    assert "favorites stay" in app.flashed[0]
    assert not apply_ or "favorites stay" in app.asked[0]


@pytest.mark.parametrize("field", ["_scrub_games_var", "_scrub_wheels_var"])
def test_gui_typed_names_are_not_ignored_without_play_statistics(scrub_app, field):
    app = scrub_app
    app._scrub_favorites_var.set(True)
    app._scrub_stats_var.set(False)
    getattr(app, field).set("sf2")
    app._run_scrub()
    assert app.ran == [] and "check Play statistics" in app.flashed[0]


def test_gui_every_game_keeps_the_old_full_scrub(scrub_app):
    app = scrub_app
    app._run_scrub()
    assert app.ran == [["scrub", "--stats"]]
