"""The runs History keeps on disk."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from spindoctor import run_history
from spindoctor.config import Config, save_config
from spindoctor.undo_records import RENAME, UndoRecord


@pytest.fixture
def folder(config_home):
    return config_home / "history"


def _run(started=1_800_000_000.0, **more):
    return {"started": started, "title": "spindoctor audit --all", "args": ["audit", "--all"], "command": "x",
            "output": "fine\n", **more}


def _everything(folder):
    return "".join(p.read_text(encoding="utf-8") for p in folder.iterdir())


def test_a_run_comes_back_and_a_second_save_replaces_it(folder):
    path = run_history.save(_run(exit_code=None))
    run_history.save(_run(started=1_800_000_001.0, title="newer"))
    run_history.save(_run(exit_code=0, output="done é\n"), path)
    newer, older = run_history.load()
    assert newer[1]["title"] == "newer"
    assert older[0] == path and older[1]["exit_code"] == 0 and older[1]["output"] == "done é\n"


def test_passwords_and_keys_never_reach_the_disk(folder):
    save_config(Config(screenscraper_pass="hunt er22", screenscraper_devpassword="dev&pass", thegamesdb_key="tgdbkey1"))
    url = "https://example.com/api?ssid=me&sspassword=hunt+er22&devpassword=dev%26pass&apikey=tgdbkey1"
    run_history.save(_run(title="x hunt er22", command="y dev&pass", args=["--key", "tgdbkey1"],
                          output=f"{url}\nhunt er22 {'x' * run_history.OUTPUT_CHARS} tgdbkey1"))
    text = _everything(folder)
    for secret in ("hunt", "dev&pass", "dev%26pass", "tgdbkey1", "ssid=me"):
        assert secret not in text
    assert "***" in text


def test_nothing_is_kept_when_the_passwords_cannot_be_read(config_home, folder):
    """They couldn't be masked either."""
    config_home.mkdir()
    (config_home / "config.json").write_text("{", encoding="utf-8")
    with pytest.raises(OSError):
        run_history.save(_run())
    assert not folder.exists()


def test_it_stays_small(folder, monkeypatch):
    monkeypatch.setattr(run_history, "KEEP", 3)
    for n in range(5):
        run_history.save(_run(started=1_800_000_000.0 + n, title=f"run {n}",
                              output="the start" + "x" * 200_000 + "the end"))
    runs = [run for _path, run in run_history.load()]
    assert [run["title"] for run in runs] == ["run 4", "run 3", "run 2"]
    assert len(list(folder.iterdir())) == 3
    for run in runs:
        assert run["output"].startswith("the start") and run["output"].endswith("the end")
        assert run_history.LEFT_OUT in run["output"] and len(run["output"]) < run_history.OUTPUT_CHARS + 200


def test_a_broken_file_hides_no_other_run(folder):
    run_history.save(_run())
    for n, text in enumerate(("", "[]", '{"started": "x"}', '{"started": 1}', "\x00\x01")):
        (folder / f"run-2027{n}.json").write_text(text, encoding="utf-8")
    assert [run["title"] for _path, run in run_history.load()] == ["spindoctor audit --all"]
    run_history.clear()
    assert not list(folder.iterdir())


def test_an_undo_record_goes_with_the_run_that_made_it():
    def run(command, started, ended, dry_run=False):
        return SimpleNamespace(args=[command], started=started, ended=ended, dry_run=dry_run)

    record = UndoRecord("renames/r.json", RENAME, "Rename a to b", "2026-12-31 14:43:05", [])
    at = record.time
    made = run("rename", at - 0.5, at + 2)
    others = [run("rename", at - 60, at - 30), run("rename", at - 1, at + 2, dry_run=True), run("audit", at - 1, at + 2)]
    assert run_history.made_by(record, others + [made]) is made
    assert run_history.made_by(record, others) is None


@pytest.mark.parametrize("args, words", [
    (["fetch-media", "--system", "MAME", "--apply"], "Download media, MAME"),
    (["fetch-media", "-s", "MAME", "--game", "orbit"], "Download media, MAME, orbit"),
    (["audit", "--all", "--no-media"], "Check games: missing games, info, and art, every system"),
    (["rename", "--system", "NES", "--game", "Orbit", "--to", "Orbit 2"], "Rename Orbit, NES"),
    (["curate", *(part for name in "ABCDE" for part in ("--system", name))], "Archive extra copies, A, B, C, and 2 more"),
    (["curate", "--undo", "--manifest", "x.json"], "Undo: Archive extra copies"),
    (["theme-apply", "--undo", "latest", "--apply"], "Undo: Apply a theme pack"),
    (["find-misplaced", "--all", "--apply"], "Move misplaced games, every system"),
    (["organize", "Sega Saturn", "--restructure", "--apply"], "Change folder layout, Sega Saturn"),
    (["doctor", "--repairs", "--apply"], "Make safe repairs"),
    (["ledblinky", "colors", "unify"], "Change button lights"),
    (["toolkit", "restart"], "toolkit restart"),
    (["rename", "--help"], "rename --help"),
    ([], ""),
])
def test_a_command_in_plain_words(args, words):
    assert run_history.describe(args) == words


def test_the_writer_keeps_going_after_a_run_it_cannot_save(folder, monkeypatch):
    writer, first, second = run_history.Writer(), SimpleNamespace(path=None), SimpleNamespace(path=None)
    folder.parent.mkdir()
    folder.write_text("in the way", encoding="utf-8")
    writer.save(first, _run())
    writer.finish(5)
    assert writer.problem and first.path is None
    folder.unlink()
    writer.save(second, _run(exit_code=None))
    writer.save(second, _run(exit_code=0))
    writer.finish(5)
    assert not writer.problem and [(path, run["exit_code"]) for path, run in run_history.load()] == [(second.path, 0)]
