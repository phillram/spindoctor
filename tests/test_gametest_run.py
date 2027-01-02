"""``spindoctor test``: whole runs, play statistics, the journal and recovery.

The GUI's Stop ends the worker with TerminateProcess, so a run must survive
being killed between any two lines.  The kill test below takes the journal,
the run pointer and the process table at a moment mid-launch, lets the run
die, puts that moment back, and checks that :func:`gametest.recover` finishes
the job: it closes what was left running and puts the statistics back.
"""
from __future__ import annotations

import json
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

import pytest
from click import unstyle
from click.testing import CliRunner

import spindoctor.config as config_mod
from spindoctor import _testrun, gametest
from spindoctor.cli import cli
from spindoctor.config import save_config

from tests.gametest_helpers import (
    WORKER_PID, FakeWindows, GameBehavior, Recorder, build_cabinet,
)

FAST = dict(game_seconds=5, launch_timeout=20, close_timeout=5, cooldown=1)


def _stats(where) -> dict:
    """Of a folder, or of the one where the cabinet *where* has them."""
    folder = where if isinstance(where, Path) else Path(where.rocketlauncher_dir) / "Data" / "Statistics"
    return {p.name: p.read_bytes() for p in sorted(folder.glob("*.ini"))}


def _setup(tmp_path, *behaviors):
    cfg = build_cabinet(tmp_path)
    fake = FakeWindows(Path(cfg.rocketlauncher_dir), list(behaviors))
    return cfg, fake, gametest.RunSettings(**FAST)


def test_a_run_writes_its_results_and_skipped_games(tmp_path, home):
    cfg, fake, settings = _setup(
        tmp_path, GameBehavior(), GameBehavior(black=True),
        GameBehavior(popup=(4, "Error", "#32770", 300, 200)))
    plan = gametest.pick_games(cfg, systems=["NES"], all_games=True)
    rec = Recorder()
    summary = gametest.run_plan(cfg, plan, settings, fake, selection={"all": True}, on_result=rec)
    assert summary.finished and summary.launched == 3
    assert summary.counts == {"PASS": 1, "WARN": 1, "FAIL": 1, "SKIPPED": 1}
    assert [c[:4] for c in rec.calls] == [(1, 3, "Alpha", "PASS"), (2, 3, "Bravo", "WARN"),
                                           (3, 3, "Charlie", "FAIL")]
    run_dir = summary.run_dir
    assert run_dir.parent == Path(cfg.test_results_dir)
    rows = gametest.read_csv(run_dir / "results.csv")
    assert [(r["Game"], r["Status"]) for r in rows] == [
        ("Missing", "SKIPPED"), ("Alpha", "PASS"), ("Bravo", "WARN"), ("Charlie", "FAIL")]
    assert "game file not found" in rows[0]["Reason"]
    assert (run_dir / rows[1]["Screenshot"]).is_file()
    info = gametest.read_run(run_dir)
    assert info["finished"] is True and info["selection"] == {"all": True} and info["seconds"] == 5
    data = json.loads((run_dir / "results.json").read_text(encoding="utf-8"))
    assert len(data["results"]) == 4 and data["run"]["finished"] is True
    assert [r["Game"] for r in gametest.read_csv(run_dir / "plan.csv")] == [
        "Alpha", "Bravo", "Charlie", "Missing"]
    assert _testrun.active_run() is None
    assert gametest.list_runs(Path(cfg.test_results_dir))[0][0] == run_dir


def test_play_statistics_are_put_back_after_every_game(tmp_path, home):
    cfg, fake, settings = _setup(tmp_path, GameBehavior(), GameBehavior(emulator="mame.exe"))
    before = _stats(cfg)
    seen = []

    def watch(f):
        # While the second game runs, the first one's launch must be gone already.
        if f.current and f.current["game"] == "galaga":
            seen.append(_stats(cfg))

    fake.on_sleep = watch
    plan = gametest.Plan(games=[gametest.PlannedGame("NES", "Alpha"), gametest.PlannedGame("MAME", "galaga")])
    summary = gametest.run_plan(cfg, plan, settings, fake)
    assert summary.stats_restored
    assert seen and seen[0] == before
    # RocketLauncher wrote NES.ini, MAME.ini (new) and Global Statistics.ini; all undone.
    assert _stats(cfg) == before
    manifest = json.loads((summary.run_dir / "stats-backup" / "manifest.json").read_text(encoding="utf-8"))
    assert {Path(e["original"]).name for e in manifest["files"]} == {"NES.ini", "Global Statistics.ini"}
    assert all(e["backup"].startswith("stats") for e in manifest["files"]) and manifest["created"]


def test_restore_stats_only_rewrites_what_changed(tmp_path):
    cfg = build_cabinet(tmp_path)
    rl = Path(cfg.rocketlauncher_dir)
    manifest = gametest.backup_stats(rl, tmp_path / "bk")
    assert gametest.restore_stats(rl, manifest) == (0, 0)
    (rl / "Data" / "Statistics" / "NES.ini").write_text("changed", encoding="utf-8")
    (rl / "Settings" / "Global Statistics").mkdir(parents=True)
    (rl / "Settings" / "Global Statistics" / "NES.ini").write_text("new", encoding="utf-8")
    assert gametest.restore_stats(rl, manifest) == (1, 1)
    assert not (rl / "Settings" / "Global Statistics" / "NES.ini").exists()


class _Killed(BaseException):
    """Stands in for TerminateProcess: nothing may catch it."""


def test_a_run_killed_mid_launch_is_recovered_and_resumed(tmp_path, home):
    cfg, fake, settings = _setup(tmp_path, GameBehavior(), GameBehavior(), GameBehavior())
    before = _stats(cfg)
    moment = {}

    def kill(f):
        cur = f.current
        if cur and cur["game"] == "Bravo" and f.t - cur["t0"] > 5 and not moment:
            run_dir = Path(_testrun.active_run()["run_dir"])
            moment.update(
                journal=(run_dir / "journal.json").read_bytes(),
                active=_testrun.active_file().read_bytes(),
                procs=dict(f.procs), times=dict(f.start_times), windows=list(f.windows),
                run_dir=run_dir)
            raise _Killed()

    fake.on_sleep = kill
    plan = gametest.pick_games(cfg, systems=["NES"], all_games=True)
    with pytest.raises(_Killed):
        gametest.run_plan(cfg, plan, settings, fake)

    # Put back the moment of the kill: no finally ran, the game is still open.
    run_dir = moment["run_dir"]
    (run_dir / "journal.json").write_bytes(moment["journal"])
    _testrun.active_file().write_bytes(moment["active"])
    fake.procs, fake.start_times, fake.windows = moment["procs"], moment["times"], moment["windows"]
    fake.current["rl"].returncode = None
    fake.on_sleep = None
    del fake.procs[WORKER_PID]  # the killed worker
    journal = json.loads(moment["journal"])
    assert journal["stats"]["restored"] is False
    assert journal["current"]["game"] == "Bravo"
    assert [p["name"] for p in journal["current"]["processes"]] == ["RocketLauncher.exe", "nestopia.exe"]

    report = gametest.recover(cfg, fake)
    assert report.run_dir == run_dir
    assert report.closed == ["nestopia.exe"]  # RocketLauncher quit with its emulator
    assert _stats(cfg) == before  # including the stats RocketLauncher wrote as it closed
    assert _testrun.active_run() is None
    assert gametest.read_run(run_dir)["interrupted"] is True
    assert gametest.recover(cfg, fake) is None  # nothing left to do

    # --resume: Alpha is done, Bravo (cut off) and Charlie run now.
    plan = gametest.plan_from_rows(gametest.read_csv(run_dir / "plan.csv"))
    rec = Recorder()
    summary = gametest.run_plan(cfg, plan, settings, fake, run_dir=run_dir, on_result=rec)
    assert summary.finished
    assert [c[:3] for c in rec.calls] == [(2, 3, "Bravo"), (3, 3, "Charlie")]
    games = [r["Game"] for r in gametest.read_csv(run_dir / "results.csv")]
    assert sorted(games) == ["Alpha", "Bravo", "Charlie", "Missing"]
    assert _stats(cfg) == before


def _journal_run(tmp_path, cfg, current, worker=None, restored=True):
    run_dir = tmp_path / "runs" / "r1"
    run_dir.mkdir(parents=True)
    gametest._save_run(run_dir, {"started": "x", "finished": False})
    manifest = gametest.backup_stats(Path(cfg.rocketlauncher_dir), run_dir / "stats-backup")
    gametest.Journal(run_dir / "journal.json", {
        "current": current, "stats": {"manifest": str(manifest), "restored": restored}}).save()
    _testrun.set_active(run_dir, worker or {"pid": 1, "started": 1.0})
    return run_dir


def test_recover_refuses_while_the_run_is_still_going(tmp_path, home):
    cfg, fake, _ = _setup(tmp_path)
    _journal_run(tmp_path, cfg, {}, worker={"pid": WORKER_PID, "started": 1000.0 + WORKER_PID})
    with pytest.raises(_testrun.ActiveRunError, match="already running"):
        gametest.recover(cfg, fake)
    assert _testrun.active_run() is not None


def test_recover_leaves_a_reused_pid_alone(tmp_path, home):
    cfg, fake, _ = _setup(tmp_path)
    other = fake.add_proc("RocketLauncher.exe", 100, started=5000.0)
    _journal_run(tmp_path, cfg, {"launch_at": 9000.0, "processes": [
        {"pid": other, "name": "RocketLauncher.exe", "started": 4000.0}]})
    report = gametest.recover(cfg, fake)
    assert report.closed == [] and other in fake.procs


def test_recover_finds_a_rocketlauncher_started_before_its_pid_was_written(tmp_path, home):
    cfg, fake, _ = _setup(tmp_path)
    old = fake.add_proc("RocketLauncher.exe", 100, started=10.0)
    rl = fake.add_proc("RocketLauncher.exe", WORKER_PID, started=2000.0)
    emu = fake.add_proc("nestopia.exe", rl, started=2003.0)
    _journal_run(tmp_path, cfg, {"launch_at": 2000.0, "processes": []})
    report = gametest.recover(cfg, fake)
    assert report.closed == ["nestopia.exe", "RocketLauncher.exe"]
    assert old in fake.procs and emu not in fake.procs


# ─── what a recovery does to the play statistics ──────────────────────────────

def _rl_table(section, key, rows, with_system):
    lines = [f"[{section}]"]
    rows = sorted(rows, key=lambda r: -r[2])
    for i in range(1, 11):
        system, game, value = rows[i - 1] if i <= len(rows) else ("", "", -3)
        lines += [f"{i}_System={system}"] * with_system
        lines += [f"{i}_Name={game}", f"{i}_Description={game}", f"{i}_{key}={value}"]
    return lines + [""]


def _average(count, total):
    return total // count if count else ""


def _write_plays(cfg, plays, sign="%p", older_layout=False, others=50) -> None:
    """The statistics files RocketLauncher has after *plays*: ``(system, game,
    when, seconds)``, oldest first. *sign*: of the dates, none in many Windows
    languages. *others*: seconds only the totals still hold."""
    rl = Path(cfg.rocketlauncher_dir)
    for old in (*(rl / "Data" / "Statistics").glob("*.ini"), *(rl / "Settings" / "Global Statistics").glob("*.ini")):
        old.unlink()
    folder = rl / "Settings" / "Global Statistics" if older_layout else rl / "Data" / "Statistics"
    folder.mkdir(parents=True, exist_ok=True)
    wheels: dict = {}
    last: dict = {}
    for system, game, when, seconds in plays:
        date = datetime.fromtimestamp(when).strftime(f"%A %B %d, %Y %I:%M:%S {sign}").strip()
        count, total, _last = wheels.setdefault(system, {}).get(game, (0 if older_layout else -2, 0, ""))
        wheels[system][game] = (count + 1, total + seconds, date)
        last.pop((system, game), None)
        last[system, game] = date

    def tables(rows, with_system):
        return [line for section, key, value in (
            ("TopTen_Time_Played", "Time_Played", lambda count, total, _last: total),
            ("TopTen_Times_Played", "Times_Played", lambda count, total, _last: count),
            ("Top_Ten_Average_Time_Played", "Time_Played", lambda count, total, _last: _average(count, total)),
        ) for line in _rl_table(section, key, [(s, g, value(*v)) for s, g, v in rows], with_system)]

    everything = [(s, g, v) for s, games in wheels.items() for g, v in games.items()]
    for system, games in wheels.items():
        total = sum(v[1] for v in games.values()) + others
        lines = ["[General]", f"System_Total_Played_Time={total}", ""]
        lines += tables([r for r in everything if r[0] == system], False)
        for game, (count, total, date) in games.items():
            lines += [f"[{game}]", f"Number_of_Times_Played={count}", f"Last_Time_Played={date}",
                      f"Average_Time_Played={_average(count, total)}", f"Total_Time_Played={total}", ""]
        (folder / f"{system}.ini").write_bytes("\r\n".join(lines).rstrip("\r\n").encode())
    totals = [(s, sum(v[1] for v in games.values()) + others) for s, games in wheels.items()]
    lines = ["[General]", f"Total_Global_Played_Time={sum(n for _s, n in totals)}", "", "[Last_Played_Games]"]
    recent = [(*key, date) for key, date in reversed(list(last.items()))]
    for i in range(1, 11):
        system, game, date = recent[i - 1] if i <= len(recent) else ("", "", "")
        lines += [f"{i}_System={system}", f"{i}_Name={game}", f"{i}_Description={game}", f"{i}_Date={date}"]
    lines += ["", "[TopTen_System_Most_Played]"]
    totals.sort(key=lambda row: -row[1])
    for i in range(1, 11):
        system, seconds = totals[i - 1] if i <= len(totals) else ("", "")
        lines += [f"{i}_Name={system}", f"{i}_Time_Played={seconds}"]
    lines += ["", *tables(everything, True)]
    (folder / "Global Statistics.ini").write_bytes("\r\n".join(lines).rstrip("\r\n").encode())


T0 = 1_767_200_000.0
DAY = 86400
# By the cabinet's clock, in any time zone: an afternoon hour and one past midnight.
EVENING = datetime(2025, 12, 31, 20, 5).timestamp()
MIDNIGHT = datetime(2026, 1, 1, 0, 5).timestamp()
# Played last: galaga, Alpha, Bravo. No two games were played as often, so their order in a table is certain.
BEFORE = [*[("NES", "Alpha", T0 - n * DAY, 100) for n in (20, 19, 18, 17, 16)],
          *[("NES", "Bravo", T0 - n * DAY, 300) for n in (11, 10, 9, 8)],
          ("NES", "Alpha", T0 - 7.5 * DAY, 100), *[("MAME", "galaga", T0 - n * DAY, 70) for n in (7, 6, 5)]]
LATER = [("NES", "Bravo", T0 + DAY, 300), ("PC Games", "Doom", T0 + 3 * DAY, 4000)]


@pytest.mark.parametrize("play, later, launch, layout", [
    # A game played before, and one never played: both with others' plays since.
    (("NES", "Alpha", T0 + 4, 20), [LATER[0], ("MAME", "pacman", T0 + 2 * DAY, 60), LATER[1]], {}, {}),
    (("NES", "Charlie", T0 + 4, 20), LATER, {}, {}),
    (("NES", "Alpha", T0 + 4, 20), [], {}, {}),
    (("NES", "Charlie", T0 + 4, 20), [], {}, {}),
    (("NES", "Charlie", T0 + 4, 20), LATER, {}, {"older_layout": True}),
    # It was the last one in its file, and a new game follows it there now.
    (("NES", "Bravo", T0 + 4, 20), [("NES", "Charlie", T0 + DAY, 300)], {}, {}),
    # RocketLauncher saved when the play ended.
    (("NES", "Alpha", T0 + 2004, 2000), LATER, {}, {}),
    # A Windows language without AM and PM.
    (("NES", "Alpha", EVENING + 4, 20), LATER, {"launch_at": EVENING}, {"sign": ""}),
    (("NES", "Alpha", MIDNIGHT + 4, 20), LATER, {"launch_at": MIDNIGHT}, {"sign": ""}),
    # A big game was unpacked first; the second record is an older version's.
    (("NES", "Alpha", T0 + 400, 20), LATER, {"start_by": T0 + 450}, {}),
    (("NES", "Alpha", T0 + 400, 20), LATER, {"timeout": 420}, {}),
    # Launched from a wheel whose Games.ini points to MAME, now or when it was launched.
    (("MAME", "galaga", T0 + 4, 20), LATER, {"system": "Shooters"}, {}),
    (("MAME", "1942", T0 + 4, 20), LATER, {"system": "Shooters", "stats_system": "MAME"}, {}),
])
def test_a_late_recovery_takes_out_only_the_launch_that_was_cut_off(tmp_path, home, play, later, launch, layout):
    cfg = build_cabinet(tmp_path)
    folder = Path(cfg.rocketlauncher_dir) / ("Settings/Global Statistics" if layout.get("older_layout") else "Data/Statistics")
    games = Path(cfg.rocketlauncher_dir) / "Settings" / "Shooters" / "Games.ini"
    games.parent.mkdir()
    games.write_text("[galaga]\nSystem=MAME\n", encoding="utf-8")
    launch = dict(launch)
    cfg.test_launch_timeout = launch.pop("timeout", 20)
    _write_plays(cfg, BEFORE, **layout)
    run_dir = _journal_run(tmp_path, cfg, {"system": play[0], "game": play[1], "launch_at": T0, **launch}, restored=False)
    _write_plays(cfg, [*BEFORE, *later], **layout)
    wanted = _stats(folder)
    _write_plays(cfg, [*BEFORE, play, *later], **layout)
    found = _stats(folder)
    report = gametest.recover(cfg, None)
    assert _stats(folder) == wanted
    copy = run_dir / "stats-before-recovery"
    assert _stats(copy / "stats" / folder.relative_to(cfg.rocketlauncher_dir)) == found
    assert any(str(copy) in m for m in report.messages)
    assert _testrun.active_run() is None


def test_a_recovery_fills_in_the_totals_the_test_launch_blanked(tmp_path, home):
    cfg = build_cabinet(tmp_path)
    _write_plays(cfg, BEFORE, others=0)
    _journal_run(tmp_path, cfg, {"system": "NES", "game": "Alpha", "launch_at": T0}, restored=False)
    _write_plays(cfg, [*BEFORE, *LATER], others=0)
    wanted = _stats(cfg)
    _write_plays(cfg, [*BEFORE, ("NES", "Alpha", T0 + 4, 20), *LATER], others=0)
    for name in ("NES.ini", "Global Statistics.ini"):
        path = Path(cfg.rocketlauncher_dir) / "Data" / "Statistics" / name
        path.write_bytes(re.sub(rb"(Total_(?:Global_)?Played_Time=)\d+", rb"\1", path.read_bytes()))
    gametest.recover(cfg, None)
    assert _stats(cfg) == wanted


@pytest.mark.parametrize("name", ["NES.ini", "Global Statistics.ini"])
@pytest.mark.parametrize("damage", [
    lambda data: b"", lambda data: b"\0" * len(data), lambda data: data[:len(data) // 2], None,
], ids=["empty", "zero bytes", "cut short", "gone"])
def test_a_recovery_puts_damaged_statistics_back(tmp_path, home, name, damage):
    """What a power cut leaves of a file RocketLauncher was writing."""
    cfg = build_cabinet(tmp_path)
    _write_plays(cfg, BEFORE)
    before = _stats(cfg)
    _journal_run(tmp_path, cfg, {"system": "NES", "game": "Alpha", "launch_at": T0}, restored=False)
    later = [("MAME", "pacman", T0 + DAY, 60)]
    _write_plays(cfg, [*BEFORE, *later])
    wanted = {**_stats(cfg), name: before[name]}
    _write_plays(cfg, [*BEFORE, ("NES", "Alpha", T0 + 4, 20), *later])
    path = Path(cfg.rocketlauncher_dir) / "Data" / "Statistics" / name
    data = path.read_bytes()
    path.unlink()
    if damage:
        path.write_bytes(damage(data))
    report = gametest.recover(cfg, None)
    assert "Damaged" in report.messages[0] and str(path) in report.messages[0]
    after = _stats(cfg)
    assert after[name] == before[name] and after["MAME.ini"] == wanted["MAME.ini"]
    if name != "NES.ini":   # else its launch went with the damaged file, and is still in the other one
        assert after == wanted


@pytest.mark.parametrize("damaged, later, says", [
    # Galaga was played since, on a wheel whose file the power cut took.
    ("MAME.ini", [("MAME", "galaga", T0 + DAY, 60)], "Took the test launch of Alpha (NES) out"),
    # A wheel that had no statistics when the test began.
    ("PC Games.ini", [("PC Games", "Doom", T0 + DAY, 4000)], "Took the test launch of Alpha (NES) out"),
    # The launch's own file, with a later play of another game, and of the same one.
    ("NES.ini", [("NES", "Bravo", T0 + DAY, 300)], "It may still count the test launch of Alpha (NES)"),
    ("NES.ini", [("NES", "Alpha", T0 + DAY, 300)], "It may still count the test launch of Alpha (NES)"),
])
def test_a_recovery_keeps_plays_that_only_the_global_file_still_has(tmp_path, home, damaged, later, says):
    cfg = build_cabinet(tmp_path)
    folder = Path(cfg.rocketlauncher_dir) / "Data" / "Statistics"
    _write_plays(cfg, BEFORE)
    before = _stats(cfg)
    _journal_run(tmp_path, cfg, {"system": "NES", "game": "Alpha", "launch_at": T0}, restored=False)
    _write_plays(cfg, [*BEFORE, *later])
    wanted = _stats(cfg)["Global Statistics.ini"]
    _write_plays(cfg, [*BEFORE, ("NES", "Alpha", T0 + 4, 20), *later])
    found = _stats(cfg)["Global Statistics.ini"]
    (folder / damaged).write_bytes(b"\0" * 200)

    message = "\n".join(gametest.recover(cfg, None).messages)
    after = _stats(cfg)
    assert says in message and str(folder / damaged) in message
    assert after["Global Statistics.ini"] == (found if damaged == "NES.ini" else wanted)
    assert after["NES.ini"] == before["NES.ini"] and after["MAME.ini"] == before["MAME.ini"]
    assert _testrun.active_run() is None


def test_a_recovery_that_stops_halfway_names_what_it_put_back(tmp_path, home, monkeypatch):
    cfg = build_cabinet(tmp_path)
    _write_plays(cfg, BEFORE)
    _journal_run(tmp_path, cfg, {"system": "NES", "game": "Alpha", "launch_at": T0}, restored=False)
    for name in ("MAME.ini", "NES.ini"):
        (Path(cfg.rocketlauncher_dir) / "Data" / "Statistics" / name).write_bytes(b"")
    real_write, written = gametest.atomic_write_bytes, []

    def in_use(path, *args, **kwargs):
        if Path(path).suffix == ".ini" and any(p.suffix == ".ini" for p in written):
            raise PermissionError(13, "in use", str(path))
        written.append(Path(path))
        return real_write(path, *args, **kwargs)
    monkeypatch.setattr(gametest, "atomic_write_bytes", in_use)
    with pytest.raises(_testrun.ActiveRunError) as caught:
        gametest.recover(cfg, None)
    put_back = [p for p in written if p.suffix == ".ini"]
    assert len(put_back) == 1 and f"put back as they were before the test: {put_back[0]}." in str(caught.value)


def _undecodable_global(folder):
    (folder / "Global Statistics.ini").write_bytes(b"\xff\xfe[")


def _mixed_encodings(folder):
    """A game name the encoding of ``Global Statistics.ini`` has no letters for."""
    path = folder / "Global Statistics.ini"
    path.write_bytes(path.read_bytes().replace(b"[General]", b"; caf\xe9\r\n[General]"))
    path = folder / "MAME.ini"
    path.write_bytes(path.read_bytes().replace(b"galaga", "\u014ckami".encode()))


@pytest.mark.parametrize("current, later, says, change", [
    # The same game again, a play the run didn't start, and a record without the game.
    ({"system": "NES", "game": "Alpha", "launch_at": T0}, [("NES", "Alpha", T0 + 4, 20), ("NES", "Alpha", T0 + DAY, 800)],
     "can't be taken out alone", None),
    ({"system": "NES", "game": "Alpha", "launch_at": T0}, [("NES", "Alpha", T0 + DAY, 800)], "can't be taken out alone", None),
    ({"system": "NES", "game": "Alpha", "launch_at": T0}, [("NES", "Bravo", T0 + DAY, 300)], "wasn't found among them", None),
    ({}, [("NES", "Alpha", T0 + 4, 20), ("PC Games", "Doom", T0 + DAY, 4000)], "wasn't found among them", None),
    # A file that can't be read, and one that can't hold what belongs in it.
    *[({"system": "NES", "game": "Alpha", "launch_at": T0}, [("NES", "Alpha", T0 + 4, 20), *LATER],
       "can't be taken out alone", change) for change in (_undecodable_global, _mixed_encodings)],
])
def test_a_recovery_that_cannot_take_out_the_launch_says_how_to_go_back(
        tmp_path, home, current, later, says, change):
    cfg = build_cabinet(tmp_path)
    save_config(cfg)
    folder = Path(cfg.rocketlauncher_dir) / "Data" / "Statistics"
    change = change or (lambda folder: None)
    _write_plays(cfg, BEFORE)
    change(folder)
    before = _stats(cfg)
    _journal_run(tmp_path, cfg, current, restored=False)
    _write_plays(cfg, [*BEFORE, *later])
    change(folder)
    found = _stats(cfg)
    message = "\n".join(gametest.recover(cfg, None).messages)
    assert _stats(cfg) == found
    assert says in message and _testrun.active_run() is None
    # Its command puts back what was there before the test, and the other folder it names what is there now.
    new = set(found) - set(before)
    assert all(str(folder / name) in message for name in new)
    command = re.search(r'^spindoctor (scrub-restore) "(.+)" (--apply)$', message, re.M).groups()
    current_ones = re.search(r"current ones is in (.+stats-before-recovery)\.", message).group(1)
    for args, stats in ((command, before), (["scrub-restore", current_ones, "--apply"], found)):
        result = CliRunner().invoke(cli, args)
        assert result.exit_code == 0, result.output
        assert {**found, **stats} == _stats(cfg)


@pytest.mark.parametrize("later", [[], LATER])
def test_a_recovery_that_cannot_write_the_statistics_can_be_run_again(tmp_path, home, monkeypatch, later):
    from spindoctor import statsclear

    cfg = build_cabinet(tmp_path)
    _write_plays(cfg, BEFORE)
    _journal_run(tmp_path, cfg, {"system": "NES", "game": "Alpha", "launch_at": T0}, restored=False)
    _write_plays(cfg, [*BEFORE, *later])
    wanted = _stats(cfg)
    _write_plays(cfg, [*BEFORE, ("NES", "Alpha", T0 + 4, 20), *later])
    real = gametest.atomic_write_bytes

    def locked(path, data):
        if Path(path).name == "Global Statistics.ini":
            raise PermissionError(13, "in use", str(path))
        real(path, data)

    with monkeypatch.context() as patch:
        for module in (gametest, statsclear):
            patch.setattr(module, "atomic_write_bytes", locked)
        with pytest.raises(_testrun.ActiveRunError, match="couldn't be"):
            gametest.recover(cfg, None)
    assert _testrun.active_run() is not None
    gametest.recover(cfg, None)
    assert _stats(cfg) == wanted and _testrun.active_run() is None


@pytest.mark.parametrize("damage, says", [
    (lambda run, rl: _testrun.active_file().write_bytes(b"\0" * 80), "is damaged"),
    (lambda run, rl: run.rename(run.with_name("moved")), "wasn't found"),
    (lambda run, rl: (run / "journal.json").write_bytes(b"\0" * 80), "missing or damaged"),
    (lambda run, rl: shutil.rmtree(run / "stats-backup"), "can't be read"),
    (lambda run, rl: rl.rename(rl.with_name("other drive")), "RocketLauncher folder wasn't found"),
])
def test_a_recovery_that_cannot_do_its_work_says_so_and_keeps_the_marker(tmp_path, home, monkeypatch, damage, says):
    cfg = build_cabinet(tmp_path)
    save_config(cfg)
    monkeypatch.setattr(sys, "platform", "linux")
    run_dir = _journal_run(tmp_path, cfg, {"system": "NES", "game": "Alpha", "launch_at": T0}, restored=False)
    _write_plays(cfg, BEFORE)
    damage(run_dir, Path(cfg.rocketlauncher_dir))
    found = _stats(cfg)
    result = CliRunner().invoke(cli, ["test", "--recover"])
    output = " ".join(result.output.split())
    assert result.exit_code == 1, result.output
    assert says in output and "active.json" in output and "Finished" not in output
    assert _testrun.active_run() is not None and _stats(cfg) == found


def test_damaged_lines_in_the_results_are_left_out_and_counted(tmp_path, home):
    """What a power cut leaves: zero bytes, half a row, and text that isn't any."""
    cfg, fake, settings = _setup(tmp_path, *[GameBehavior()] * 3)
    plan = gametest.pick_games(cfg, systems=["NES"], all_games=True)
    run_dir = gametest.run_plan(cfg, plan, settings, fake).run_dir
    results = run_dir / "results.csv"
    missing, alpha, bravo, charlie = gametest.read_csv(results)
    alpha["Details"] = 'two\nlines, "quoted"'
    gametest._write_csv(results, gametest.RESULT_FIELDS, [missing, alpha])
    with open(results, "ab") as fh:
        fh.write(b'NES,Bravo,FAIL,"cut sh\r\n' + b"\0" * 64 + b"\r\n" + b"NES,Br\xff,PASS\r\n")
    gametest._write_csv(results, gametest.RESULT_FIELDS, [charlie], append=True)
    with open(results, "ab") as fh:
        fh.write(b"NES,Delta,PA")
    damaged = []
    assert gametest.read_csv(results, damaged) == [missing, alpha, charlie]
    assert len(damaged) == 4

    # A recovery finishes, and --resume tests the lost game again.
    _testrun.set_active(run_dir, {"pid": 1})
    assert "Left out 4 damaged lines in results.csv." in gametest.recover(cfg, fake).messages
    assert _testrun.active_run() is None
    fake.behaviors = [GameBehavior()]
    gametest.run_plan(cfg, plan, settings, fake, run_dir=run_dir)
    damaged = []
    assert [r["Game"] for r in gametest.read_csv(results, damaged)] == ["Missing", "Alpha", "Charlie", "Bravo"]
    assert not damaged and (run_dir / "results-damaged.csv").is_file()


def test_recover_with_nothing_to_do(home, tmp_path):
    cfg, fake, _ = _setup(tmp_path)
    assert gametest.recover(cfg, fake) is None


def test_ctrl_c_closes_the_game_and_puts_the_stats_back(tmp_path, home):
    cfg, fake, settings = _setup(tmp_path, GameBehavior())
    before = _stats(cfg)

    def interrupt(f):
        if f.current and f.t - f.current["t0"] > 4:
            f.on_sleep = None
            raise KeyboardInterrupt

    fake.on_sleep = interrupt
    plan = gametest.Plan(games=[gametest.PlannedGame("NES", "Alpha")])
    with pytest.raises(KeyboardInterrupt):
        gametest.run_plan(cfg, plan, settings, fake)
    assert "nestopia.exe" in fake.terminated
    assert _stats(cfg) == before
    assert _testrun.active_run() is None
    run_dir = gametest.list_runs(Path(cfg.test_results_dir))[0][0]
    assert gametest.read_run(run_dir)["finished"] is False


def test_a_stop_request_ends_the_run_after_the_current_game(tmp_path, home):
    cfg, fake, settings = _setup(tmp_path, GameBehavior(), GameBehavior())

    def stop_after_first(number, total, item, result, left):
        (Path(_testrun.active_run()["run_dir"]) / "stop-request").write_text("", encoding="utf-8")

    plan = gametest.Plan(games=[gametest.PlannedGame("NES", "Alpha"), gametest.PlannedGame("NES", "Bravo")])
    summary = gametest.run_plan(cfg, plan, settings, fake, on_result=stop_after_first)
    assert summary.launched == 1 and not summary.finished
    assert len(fake.launches) == 1


def test_stop_after_this_game_lets_it_get_its_result(tmp_path, home):
    """It closed the open game within a second and gave it no result, like Stop."""
    cfg, fake, settings = _setup(tmp_path, GameBehavior(), GameBehavior(creates=("emu/saves/bravo.srm",)))

    def click(f):
        if f.current and f.current["emu"]:
            f.on_sleep = None
            (Path(_testrun.active_run()["run_dir"]) / _testrun.STOP_AFTER_GAME).write_text("", encoding="utf-8")

    fake.on_sleep = click
    plan = gametest.Plan(games=[gametest.PlannedGame("NES", "Alpha"), gametest.PlannedGame("NES", "Bravo")])
    stopped = gametest.run_plan(cfg, plan, settings, fake, cleanup="remove")
    assert stopped.launched == 1 and not stopped.finished
    assert [(r["Game"], r["Status"]) for r in gametest.read_csv(stopped.run_dir / "results.csv")] == [("Alpha", "PASS")]
    again = gametest.run_plan(cfg, plan, settings, fake, run_dir=stopped.run_dir)
    assert again.finished and [args[2] for args in fake.launches] == ["Alpha", "Bravo"]
    assert not (tmp_path / "emu" / "saves" / "bravo.srm").exists()      # the first part's "remove" still holds


@pytest.mark.parametrize("request_file", [_testrun.STOP_NOW, _testrun.STOP_AFTER_GAME])
@pytest.mark.parametrize("when", ["hyperspin starts", "the folders are listed"])
def test_stop_is_noticed_before_the_first_game(tmp_path, home, when, request_file):
    """It wasn't, for up to three minutes, so the window ended the run by force."""
    cfg, fake, settings = _setup(tmp_path)
    fake.hyperspin.reacts_to_keys = False           # a long intro that can't be skipped

    def ask():
        (Path(_testrun.active_run()["run_dir"]) / request_file).write_text("", encoding="utf-8")

    if when == "hyperspin starts":
        fake.on_sleep = lambda f: ask() if f.hs and f.t - f.hs["t0"] > 4 else None
    else:
        watch = fake.watch_folder
        fake.watch_folder = lambda root: (ask(), watch(root))[1]
    started = fake.t
    summary = gametest.run_plan(cfg, gametest.Plan(games=[gametest.PlannedGame("NES", "Alpha")]), settings, fake,
                                with_hyperspin=True)
    assert fake.t - started < 15 and not summary.finished and summary.launched == 0
    assert not any("RocketLauncher" in args[0] for args in fake.launches)
    assert "HyperSpin.exe" not in {p.name for p in fake.list_processes()}
    assert (summary.run_dir / "baseline.bin").exists() == (when == "hyperspin starts")
    assert all(w.closed for w in fake.watchers)
    assert _testrun.active_run() is None


def test_stop_cuts_the_last_folder_listing_short_and_says_so(tmp_path, home):
    cfg, fake, settings = _setup(tmp_path, GameBehavior(creates=("emu/saves/alpha.srm",)))

    def stop(*_result):
        (tmp_path / "emu" / "unseen.txt").write_text("x", encoding="utf-8")     # no watcher named it
        (Path(_testrun.active_run()["run_dir"]) / _testrun.STOP_NOW).write_text("", encoding="utf-8")

    plan = gametest.Plan(games=[gametest.PlannedGame("NES", "Alpha"), gametest.PlannedGame("NES", "Bravo")])
    summary = gametest.run_plan(cfg, plan, settings, fake, on_result=stop)
    found = [Path(r["Path"]).name for r in gametest.read_csv(summary.run_dir / "cleanup.csv")]
    assert found == ["alpha.srm"]
    assert gametest.read_run(summary.run_dir)["cleanup"]["cut_short"] is True
    assert _testrun.active_run() is None


# ─── the Custom Wheels guard ──────────────────────────────────────────────────

def test_resuming_keeps_the_play_statistics_gathered_since_the_run_stopped(tmp_path, home):
    cfg, fake, settings = _setup(tmp_path, GameBehavior(), GameBehavior(), GameBehavior())

    def stop_after_first(number, total, item, result, left):
        (Path(_testrun.active_run()["run_dir"]) / "stop-request").write_text("", encoding="utf-8")

    plan = gametest.pick_games(cfg, systems=["NES"], all_games=True)
    stopped = gametest.run_plan(cfg, plan, settings, fake, on_result=stop_after_first)
    assert not stopped.finished

    # Someone plays: one wheel's statistics change, another's are new.
    folder = Path(cfg.rocketlauncher_dir) / "Data" / "Statistics"
    (folder / "NES.ini").write_text("[Alpha]\nNumber_of_Times_Played=7\n", encoding="utf-8")
    (folder / "Genesis.ini").write_text("[Sonic]\nNumber_of_Times_Played=1\n", encoding="utf-8")
    played = _stats(cfg)

    summary = gametest.run_plan(cfg, plan, settings, fake, run_dir=stopped.run_dir)
    assert summary.finished and summary.launched == 2
    assert _stats(cfg) == played


def test_custom_wheels_are_not_rebuilt_during_a_test_run(tmp_path, home):
    from spindoctor import playtime, recent

    cfg = build_cabinet(tmp_path)
    recent.rebuild(cfg, dry_run=True)  # fine without a run
    _testrun.set_active(tmp_path / "runs" / "x", {"pid": 1})
    with pytest.raises(_testrun.ActiveRunError, match="spindoctor test --recover"):
        recent.rebuild(cfg, dry_run=False)
    with pytest.raises(_testrun.ActiveRunError):
        playtime.build_most_played_wheel(cfg)
    recent.rebuild(cfg, dry_run=True)  # a dry run writes nothing, so it may run


def test_recent_rebuild_command_explains_the_refusal(tmp_path, home):
    cfg = build_cabinet(tmp_path)
    save_config(cfg)
    _testrun.set_active(tmp_path / "runs" / "x", {"pid": 1})
    result = CliRunner().invoke(cli, ["recent", "rebuild", "--apply"])
    assert result.exit_code == 1
    assert "test --recover" in result.output


def test_stat_files_moved_but_scrub_still_finds_them(tmp_path):
    from spindoctor.cli import _collect_stat_files
    from spindoctor.playtime import stat_files

    rl = Path(build_cabinet(tmp_path).rocketlauncher_dir)
    assert sorted(_collect_stat_files(rl)) == sorted(stat_files(rl))
    assert len(stat_files(rl)) == 2


# ─── the command ──────────────────────────────────────────────────────────────

def test_without_apply_the_command_only_lists_the_games(tmp_path, home):
    save_config(build_cabinet(tmp_path))
    result = CliRunner().invoke(cli, ["test", "--system", "NES", "--all"])
    assert result.exit_code == 0, result.output
    output = unstyle(result.output)
    assert "DRY RUN" in output and "3 of 4 picked games are ready" in output
    assert "Missing" in result.output and "game file not found" in result.output
    assert not (tmp_path / "runs").exists()


def test_json_plan(tmp_path, home):
    save_config(build_cabinet(tmp_path))
    result = CliRunner().invoke(cli, ["test", "--genre", "Shooter", "--all", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert [(g["System"], g["Game"]) for g in data["games"]] == [
        ("NES", "Alpha"), ("NES", "Missing"), ("MAME", "galaga")]
    assert {s["system"] for s in data["skipped_systems"]} == {"PC Games", "Direct", "Favorites", "Orphan"}


@pytest.mark.parametrize("option, note", [("--resume", "no unfinished test run"), ("--only-failed", "No earlier test run")])
def test_json_output_is_only_json_when_there_is_nothing_to_do(tmp_path, home, capsys, option, note):
    save_config(build_cabinet(tmp_path))
    cli.main(["test", option, "--json"], standalone_mode=False)
    out, err = capsys.readouterr()
    assert json.loads(out) == {"games": [], "skipped_systems": []}
    assert note in err


def test_json_output_is_only_json_when_resuming(tmp_path, home, capsys):
    cfg = build_cabinet(tmp_path)
    save_config(cfg)
    plan = gametest.pick_games(cfg, systems=["NES"], all_games=True)
    run_dir = _testrun.tests_dir(cfg) / "20260101-000000"
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(json.dumps(
        {"started": "2026-01-01T00:00:00", "seconds": 45, "cleanup_mode": "remove"}), encoding="utf-8")
    gametest._write_csv(run_dir / "plan.csv", gametest.PLAN_FIELDS, gametest.plan_rows(plan))
    done = [{"System": "NES", "Game": "Alpha", "Status": "PASS"}, {"System": "NES", "Game": "Missing", "Status": "SKIPPED"}]
    gametest._write_csv(run_dir / "results.csv", gametest.RESULT_FIELDS, done)
    cli.main(["test", "--resume", "--json"], standalone_mode=False)
    out, err = capsys.readouterr()
    data = json.loads(out)
    # Only what is left counts, with the run's own settings.
    assert [g["Game"] for g in data["games"]] == ["Bravo", "Charlie"]
    assert (data["about_seconds"], data["cleanup"], data["resumes"]) == (120, "remove", "NES started 2026-01-01 00:00")
    assert "Resuming test run 20260101-000000 (NES started 2026-01-01 00:00): 2 of 3 games left" in " ".join(err.split())


def _saved_run(cfg, name, results, **info):
    """A run folder *name* with Alpha, Bravo, and Charlie planned, and *results* ``(game, status)``."""
    run_dir = _testrun.tests_dir(cfg) / name
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(json.dumps(info), encoding="utf-8")
    gametest._write_csv(run_dir / "plan.csv", gametest.PLAN_FIELDS, [
        {"System": "NES", "Game": "Alpha"}, {"System": "NES", "Game": "Bravo"}, {"System": "MAME", "Game": "galaga"},
        {"System": "NES", "Game": "Missing", "Reason": "game file not found"}])
    gametest._write_csv(run_dir / "results.csv", gametest.RESULT_FIELDS, [
        {"System": "MAME" if game == "galaga" else "NES", "Game": game, "Status": status} for game, status in results])
    return run_dir


def test_run_option_names_an_older_run(tmp_path, home, capsys):
    cfg = build_cabinet(tmp_path)
    save_config(cfg)
    _saved_run(cfg, "2026-01-01_100000", [("Alpha", "FAIL"), ("Missing", "SKIPPED")])
    _saved_run(cfg, "2026-01-02_100000", [("Alpha", "PASS"), ("Bravo", "FAIL"), ("Missing", "SKIPPED")])

    def games(*args):
        cli.main(["test", *args, "--json"], standalone_mode=False)
        return [g["Game"] for g in json.loads(capsys.readouterr().out)["games"]]

    assert games("--resume") == ["galaga"]
    assert games("--resume", "--run", "2026-01-01_100000") == ["Bravo", "galaga"]
    assert games("--only-failed") == ["Bravo"]
    assert games("--only-failed", "--run", "2026-01-01_100000") == ["Alpha"]


@pytest.mark.parametrize("args, note", [
    (["--resume", "--run", "2020-01-01_000000"], "--list-runs"),
    (["--system", "NES", "--run", "2026-01-01_100000"], "goes with --resume or --only-failed"),
])
def test_run_option_refuses_what_it_cannot_use(tmp_path, home, args, note):
    cfg = build_cabinet(tmp_path)
    save_config(cfg)
    _saved_run(cfg, "2026-01-01_100000", [])
    result = CliRunner().invoke(cli, ["test", *args])
    assert result.exit_code == 1 and note in " ".join(result.output.split())


def test_a_failed_launch_says_what_to_try(tmp_path, home):
    cfg, fake, settings = _setup(tmp_path, GameBehavior(), GameBehavior(popup=(4, "Error", "#32770", 300, 200)))
    plan = gametest.Plan(games=[gametest.PlannedGame("NES", "Alpha"), gametest.PlannedGame("NES", "Bravo")])
    run_dir = gametest.run_plan(cfg, plan, settings, fake).run_dir
    passed, failed = gametest.read_csv(run_dir / "results.csv")
    assert (passed["Status"], passed["Fix"], failed["Status"]) == ("PASS", "", "FAIL")
    assert "pop-up" in failed["Fix"]
    assert "What to try" in (run_dir / "report.html").read_text(encoding="utf-8")
    # A run from before fixes were saved gets the same one.
    assert gametest.suggested_fix({**failed, "Fix": ""}) == failed["Fix"]


def test_launching_needs_windows(tmp_path, home, monkeypatch):
    save_config(build_cabinet(tmp_path))
    monkeypatch.setattr(sys, "platform", "linux")
    result = CliRunner().invoke(cli, ["test", "--system", "NES", "--apply"])
    assert result.exit_code == 1
    assert "need Windows" in result.output


def test_unknown_wheel_and_missing_setup(tmp_path, home):
    cfg = build_cabinet(tmp_path)
    save_config(cfg)
    result = CliRunner().invoke(cli, ["test", "--system", "Nope"])
    assert result.exit_code == 1 and "No wheel named" in result.output
    cfg.rocketlauncher_dir = ""
    save_config(cfg)
    result = CliRunner().invoke(cli, ["test", "--system", "NES"])
    assert result.exit_code == 1 and "rocketlauncher_dir" in result.output


def test_recover_option_puts_the_stats_back(tmp_path, home, monkeypatch):
    cfg = build_cabinet(tmp_path)
    save_config(cfg)
    monkeypatch.setattr(sys, "platform", "linux")  # no process steps, stats only
    result = CliRunner().invoke(cli, ["test", "--recover"])
    assert result.exit_code == 0 and "No interrupted test run" in result.output
    _write_plays(cfg, BEFORE)
    before = _stats(cfg)
    _journal_run(tmp_path, cfg, {"system": "NES", "game": "Alpha", "launch_at": T0}, restored=False)
    _write_plays(cfg, [*BEFORE, ("NES", "Alpha", T0 + 4, 20)])
    result = CliRunner().invoke(cli, ["test", "--recover"])
    assert result.exit_code == 0, result.output
    assert "Finished an interrupted test run" in result.output
    assert _stats(cfg) == before
    assert _testrun.active_run() is None


def test_list_runs(tmp_path, home):
    cfg, fake, settings = _setup(tmp_path, GameBehavior())
    save_config(cfg)
    gametest.run_plan(cfg, gametest.Plan(games=[gametest.PlannedGame("NES", "Alpha")]), settings, fake)
    result = CliRunner().invoke(cli, ["test", "--list-runs"])
    assert result.exit_code == 0, result.output
    assert "finished" in result.output and "1 pass" in result.output


def test_list_runs_json_says_how_far_each_run_got(tmp_path, home):
    cfg = build_cabinet(tmp_path)
    save_config(cfg)
    _saved_run(cfg, "2026-01-01_100000", [("Alpha", "FAIL"), ("Missing", "SKIPPED")], interrupted=True)
    run = json.loads(CliRunner().invoke(cli, ["test", "--list-runs", "--json"]).output)[0]
    assert (run["name"], run["systems"], run["state"]) == ("2026-01-01_100000", ["NES", "MAME"], "interrupted")
    assert (run["tested"], run["planned"], run["counts"]) == (1, 3, {"FAIL": 1, "SKIPPED": 1})


def test_config_set_bounds_and_lists(tmp_path, home):
    save_config(build_cabinet(tmp_path))
    result = CliRunner().invoke(cli, ["config", "set", "test_game_seconds", "0"])
    assert result.exit_code == 1 and "Out of range" in result.output
    result = CliRunner().invoke(cli, ["config", "set", "test_skip_systems", "Toolkit, KODI"])
    assert result.exit_code == 0, result.output
    assert config_mod.load_config().test_skip_systems == ["Toolkit", "KODI"]
