"""``spindoctor test`` / ``generate-media record``: the file cleanup never looks
in HyperSpin's own ``Media`` and ``Databases``.

No game writes there, but other programs do while a run goes on: on a real
cabinet another program copied about 60 videos into ``Media\\Apple II\\Video``
during one launch, and the cleanup listed them as the game's files.  With
``test_cleanup = remove`` it would have backed them up and deleted them.  The
two folders are left out whatever ``test_cleanup_skip`` says, so a list saved
by an older version gets the protection too.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from spindoctor import _testrun, gametest, gametest_cleanup
from spindoctor.config import Config

from tests.gametest_helpers import FakeWindows, GameBehaviour, build_cabinet

SAVE = "emu/saves/Alpha.srm"
VIDEO = "hs/Media/Apple II/Video/Gold Rush! (USA) (Disk 6 Side B).mp4"
LIST = "hs/Databases/Apple II/Apple II.xml"
FAST = dict(game_seconds=5, launch_timeout=20, close_timeout=5, cooldown=0)


def _run(tmp_path, mode, **cfg_changes):
    """One launch of NES > Alpha that writes a save when it closes, while another
    program adds a wheel video and a wheel list (the watchers see both)."""
    cfg = build_cabinet(tmp_path)
    for k, v in cfg_changes.items():
        setattr(cfg, k, v)
    fake = FakeWindows(Path(cfg.rocketlauncher_dir), [GameBehaviour(creates=(SAVE,))])

    def other_program(f):
        if f.current and f.t - f.current["t0"] >= 2 and not (tmp_path / VIDEO).exists():
            f.create(VIDEO, "a wheel video")
            f.create(LIST, "<menu/>")

    fake.on_sleep = other_program
    plan = gametest.Plan(games=[gametest.PlannedGame("NES", "Alpha")])
    summary = gametest.run_plan(cfg, plan, gametest.RunSettings(**FAST), fake, cleanup=mode)
    rows = gametest.read_csv(summary.run_dir / "cleanup.csv")
    return cfg, summary, rows


def _norm(path) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


def test_remove_leaves_another_programs_wheel_media_and_lists(tmp_path, home):
    _cfg, summary, rows = _run(tmp_path, "remove", backup_dir=str(tmp_path / "backups"))
    assert (tmp_path / VIDEO).read_text(encoding="utf-8") == "a wheel video"
    assert (tmp_path / LIST).read_text(encoding="utf-8") == "<menu/>"
    # The game's own save still goes.
    assert [(r["Action"], Path(r["Path"]).name) for r in rows] == [("removed", "Alpha.srm")]
    assert not (tmp_path / SAVE).exists()


def test_report_lists_only_the_games_files(tmp_path, home):
    _cfg, summary, rows = _run(tmp_path, "report")
    assert [Path(r["Path"]).name for r in rows] == ["Alpha.srm"]
    assert gametest.read_csv(summary.run_dir / "results.csv")[0]["Cleaned"] == "1"
    skipped = {_norm(s) for s in gametest.read_run(summary.run_dir)["cleanup"]["skipped"]}
    assert {_norm(tmp_path / "hs" / "Media"), _norm(tmp_path / "hs" / "Databases")} <= skipped


def test_a_saved_list_without_them_still_skips_them(tmp_path, home):
    # A config saved by an older version, or by hand, overrides the default list.
    _cfg, _summary, rows = _run(tmp_path, "remove", test_cleanup_skip=[])
    assert (tmp_path / VIDEO).exists() and (tmp_path / LIST).exists()
    assert [Path(r["Path"]).name for r in rows] == ["Alpha.srm"]


def test_skip_folders_always_name_them(tmp_path):
    cfg = build_cabinet(tmp_path)
    data = cfg.to_dict()
    for saved in (["cache", "RocketLauncher\\Data\\Statistics"], ["cache"], [], [str(tmp_path / "emu" / "saves")]):
        data["test_cleanup_skip"] = saved
        loaded = Config.from_dict(data)
        skip = [_norm(s) for s in gametest_cleanup.skip_folders(loaded, gametest_cleanup.watched_roots(loaded), [])]
        assert _norm(tmp_path / "hs" / "Media") in skip and _norm(tmp_path / "hs" / "Databases") in skip
    # Named in the list as well: still once.
    cfg.test_cleanup_skip = ["Media", "cache"]
    skip = [_norm(s) for s in gametest_cleanup.skip_folders(cfg, gametest_cleanup.watched_roots(cfg), [])]
    assert skip.count(_norm(tmp_path / "hs" / "Media")) == 1


def test_they_come_from_the_configs_own_folders(tmp_path, monkeypatch):
    cfg = build_cabinet(tmp_path)
    assert [_norm(f) for f in gametest_cleanup.hyperspin_folders(cfg)] == [
        _norm(cfg.media_dir), _norm(cfg.databases_dir)]
    # A relative hyperspin_dir: the watched folder is resolved, so the skip is too.
    monkeypatch.chdir(tmp_path)
    cfg.hyperspin_dir = "hs"
    folders = {_norm(f) for f in gametest_cleanup.hyperspin_folders(cfg)}
    assert {_norm(Path("hs") / "Media"), _norm((tmp_path / "hs" / "Media").resolve()),
            _norm((tmp_path / "hs" / "Databases").resolve())} <= folders
    cfg.hyperspin_dir = ""
    assert gametest_cleanup.hyperspin_folders(cfg) == []


def test_a_recovery_of_an_older_run_leaves_them_too(tmp_path, home):
    # The journal of a run an older version started lists no Media or Databases.
    cfg = build_cabinet(tmp_path)
    run_dir = tmp_path / "runs" / "r1"
    run_dir.mkdir(parents=True)
    gametest._save_run(run_dir, {"started": "x", "finished": False})
    roots = gametest_cleanup.watched_roots(cfg)
    since = time.time()
    gametest_cleanup.Cleanup(cfg, run_dir, "remove", roots, [], since).start()
    gametest.Journal(run_dir / "journal.json", {"current": {}, "cleanup": {
        "mode": "remove", "roots": roots, "skip": [], "since": since}}).save()
    _testrun.set_active(run_dir, {"pid": 1})
    for rel, text in ((VIDEO, "a wheel video"), (LIST, "<menu/>"), (SAVE, "made before the kill")):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    report = gametest.recover(cfg, None)
    assert "Checked for files the games created: 1 removed." in report.messages
    assert (tmp_path / VIDEO).exists() and (tmp_path / LIST).exists() and not (tmp_path / SAVE).exists()
