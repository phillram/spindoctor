"""The real-cabinet baseline must come out the same on every machine and run."""
import pytest

from tests.harness.baseline import _summarize_changes
from tests.harness.real_cabinet import normalize_change


def test_timestamps_and_same_second_counters_normalize_away():
    names = [
        "curate-2026-12-24_093001.json",
        "curate-2026-12-24_093001_2.json",
        "curate-2026-12-24_093002_7.json",
    ]
    assert {normalize_change("added", "~/.spindoctor/curation/" + n) for n in names} == {
        "added ~/.spindoctor/curation/curate-<TS>.json"}


def test_a_numbered_name_without_a_timestamp_keeps_its_number():
    assert normalize_change("modified", "Arcade/Databases/MAME/MAME_2.xml") == \
        "modified Arcade/Databases/MAME/MAME_2.xml"


def test_rocketlauncher_settings_copies_read_the_same_from_any_copy_of_the_cabinet(tmp_path):
    from spindoctor import rl_settings

    lines = set()
    for copy in ("slot01", "slot02"):
        kept = rl_settings.good_copy_path(tmp_path / copy / "Arcade" / "RocketLauncher")
        rel = "~/.spindoctor/rocketlauncher-settings/{}/{}".format(kept.parent.name, kept.name)
        lines.add(normalize_change("added", rel))
        lines.add(normalize_change("added", "~/.spindoctor/rocketlauncher-settings/" + kept.parent.name))
    assert lines == {"added ~/.spindoctor/rocketlauncher-settings/<PATH-HASH>/RocketLauncher.ini",
                     "added ~/.spindoctor/rocketlauncher-settings/<PATH-HASH>"}


def test_names_that_normalize_alike_count_once():
    changes = ["added Backups/b-<TS>/x.ini"] * 3 + ["added Backups/b-<TS>/y.ini"]
    assert _summarize_changes(changes) == ["added Backups/b-<TS>/x.ini", "added Backups/b-<TS>/y.ini"]
    many = ["added Backups/b-<TS>/Emulators/MAME/f{}.ini".format(i % 50) for i in range(120)]
    assert _summarize_changes(many) == ["added Backups/b-<TS>/Emulators/MAME/ (50 files)"]


# ── file_checks: damage a write must not do ─────────────────────────────────

from tests.harness.file_checks import damage  # noqa: E402


def test_a_content_change_that_keeps_the_format_is_not_damage():
    before = "[Main]\r\nKey=Ölja\r\n".encode("cp1252")
    after = "[Main]\r\nKey=Ölja 2\r\nNew=1\r\n".encode("cp1252")
    assert damage("Settings.ini", before, after) == []


def test_ansi_rewritten_as_utf8_is_damage():
    before = "[Main]\r\nName=Pokémon\r\n".encode("cp1252")
    assert damage("Games.ini", before, before.decode("cp1252").encode("utf-8")) == [
        "encoding changed: ansi -> utf-8"]


def test_line_endings_and_bom_changes_are_damage():
    before = b"[Main]\r\nA=1\r\n"
    assert damage("a.ini", before, b"[Main]\nA=1\n") == ["line endings changed: crlf -> lf"]
    assert damage("a.ini", before, b"\xef\xbb\xbf[Main]\r\nA=1\r\n") == ["BOM changed: none -> UTF-8 BOM"]
    assert damage("a.ini", before, b"[Main]\r\nA=1\r\nB=2\n") == ["line endings changed: crlf -> mixed"]


def test_xml_that_stops_parsing_or_a_file_emptied_is_damage():
    good = b'<?xml version="1.0"?>\r\n<menu><game name="a"/></menu>\r\n'
    assert damage("MAME.xml", good, good.replace(b"/>", b">")) == ["XML no longer parses"]
    assert damage("MAME.xml", good, b"") == ["emptied"]
    assert damage("New.xml", None, b"<menu>") == ["new XML does not parse"]
    assert damage("New.xml", None, good) == []


def test_xml_that_never_parsed_and_binary_files_are_not_judged():
    broken = b"<menu><game name='a & b'/></menu>"
    assert damage("Odd.xml", broken, broken + b"\n") == []
    assert damage("picture.png", b"\x89PNG", b"") == []


def test_utf16_files_keep_their_bom_and_line_endings():
    before = "\ufeff[A]\r\nx=1\r\n".encode("utf-16-le")
    assert damage("Controls.ini", before, "\ufeff[A]\r\nx=2\r\n".encode("utf-16-le")) == []
    assert damage("Controls.ini", before, "[A]\r\nx=2\r\n".encode("utf-8")) == [
        "BOM changed: UTF-16 LE BOM -> none", "encoding changed: utf-16 -> ascii"]


# ── running like the cabinet: built EXEs, E:\ on another drive ──────────────

def test_commands_use_a_built_exe_only_when_the_folder_has_one(tmp_path, monkeypatch):
    from tests.harness.cli_runner import EXE_ENV, frozen_exe

    monkeypatch.delenv(EXE_ENV, raising=False)
    assert frozen_exe("spindoctor") is None
    monkeypatch.setenv(EXE_ENV, str(tmp_path))
    assert frozen_exe("spindoctor") is None
    (tmp_path / "spindoctor-cli.exe").write_bytes(b"MZ")
    assert frozen_exe("spindoctor") == tmp_path / "spindoctor-cli.exe"


def test_the_guard_hook_does_nothing_without_the_harness(monkeypatch):
    import runpy
    from pathlib import Path

    monkeypatch.delenv("SPINDOCTOR_HARNESS_GUARD", raising=False)
    import socket
    before = socket.getaddrinfo
    runpy.run_path(str(Path(__file__).parent / "harness" / "frozen_guard_hook.py"))
    assert socket.getaddrinfo is before


def test_a_cabinet_with_e_elsewhere_finds_its_roms_there(tmp_path):
    from tests.harness.real_cabinet import RealCabinet

    inside = RealCabinet(root=tmp_path / "Cabinet")
    assert inside.roms == tmp_path / "Cabinet" / "E" / "Games"
    apart = RealCabinet(root=tmp_path / "Cabinet", e_dir=tmp_path / "other" / "E")
    assert apart.roms == tmp_path / "other" / "E" / "Games"


def test_cabinet_paths_point_at_an_e_drive_elsewhere(tmp_path):
    from tests.harness.real_cabinet import _relocate_text

    text = "Rom_Path=E:\\Games\\NES\nPath=D:\\Arcade\\Emulators\\x.exe\n"
    out = _relocate_text(text, tmp_path / "Cabinet", tmp_path / "other" / "E")
    assert "Rom_Path={}\\Games\\NES".format(tmp_path / "other" / "E") in out
    assert "Path={}\\Emulators\\x.exe".format(tmp_path / "Cabinet" / "Arcade") in out


# ── keeping the per-worker cabinet copy's snapshot current ──────────────────

from tests.harness.real_cabinet import _refresh, rename_listxml_cache, snapshot  # noqa: E402


def test_refreshing_restored_paths_matches_a_full_rescan(tmp_path):
    (tmp_path / "Media" / "MAME").mkdir(parents=True)
    (tmp_path / "Media" / "MAME" / "a.png").write_bytes(b"")
    (tmp_path / "Settings.ini").write_text("x=1\n")
    snap = snapshot(tmp_path)
    # a command added a folder and a file, changed one file and deleted another; then
    # the sandbox put everything back except the changed file's new date
    (tmp_path / "New" / "Deep").mkdir(parents=True)
    (tmp_path / "Settings.ini").write_text("x=22\n")
    (tmp_path / "Media" / "MAME" / "a.png").unlink()
    (tmp_path / "Media" / "MAME" / "a.png").write_bytes(b"")
    import shutil
    shutil.rmtree(tmp_path / "New")
    _refresh(snap, tmp_path, ["New", "New/Deep", "Settings.ini", "Media/MAME/a.png"])
    assert snap == snapshot(tmp_path)


def test_a_case_only_rename_put_back_leaves_one_name_in_the_snapshot(tmp_path):
    """A command replaced Controls.ini as controls.ini; the sandbox put the
    original back. On Windows both names answer, but only one file is there."""
    import os
    (tmp_path / "Controls.ini").write_text("[pacman]\n")
    snap = snapshot(tmp_path)
    os.replace(tmp_path / "Controls.ini", tmp_path / "tmp")
    os.replace(tmp_path / "tmp", tmp_path / "controls.ini")
    snap.update(snapshot(tmp_path))
    # restore: remove the added name first, then copy the original back
    (tmp_path / "controls.ini").unlink()
    (tmp_path / "Controls.ini").write_text("[pacman]\n")
    _refresh(snap, tmp_path, ["controls.ini", "Controls.ini"])
    assert snap == snapshot(tmp_path) and list(snap) == ["Controls.ini"]


def test_a_restored_folder_brings_back_its_contents_in_the_snapshot(tmp_path):
    (tmp_path / "Gone").mkdir()
    (tmp_path / "Gone" / "f.txt").write_text("1")
    snap = snapshot(tmp_path)
    _refresh(snap, tmp_path, ["Gone"])
    assert snap == snapshot(tmp_path)


def test_each_cached_listxml_follows_the_cabinet_copy(tmp_path):
    import json
    import os

    from spindoctor.ledblinky import listxml_cache_path
    from tests.harness.real_cabinet import _listxml_note

    template_home = tmp_path / "template-home"
    template_home.mkdir()
    _listxml_note(template_home).write_text(json.dumps({
        "mame64-00000000.xml": "Arcade/Emulators/MAME/mame64.exe",
        "hbmame64-11111111.xml": "Arcade/Emulators/HBMAME/hbmame64.exe"}))
    home = tmp_path / "slot01" / "home"
    cache = home / ".spindoctor" / "mame_listxml_cache"
    cache.mkdir(parents=True)
    for name in ("mame64-00000000.xml", "hbmame64-11111111.xml"):
        (cache / name).write_text("<mame/>")
        os.utime(cache / name, (1_000_000, 2_000_000))
    root = tmp_path / "slot01" / "Cabinet"
    rename_listxml_cache(home, template_home, root)
    want = {listxml_cache_path(str(root / "Arcade/Emulators/MAME/mame64.exe")).name,
            listxml_cache_path(str(root / "Arcade/Emulators/HBMAME/hbmame64.exe")).name}
    assert {p.name for p in cache.iterdir()} == want
    assert all(p.stat().st_mtime == 2_000_000 for p in cache.iterdir())  # still newer than MAME


def test_files_spindoctor_adds_to_its_own_e_folder_are_copies_not_damage(tmp_path):
    """The cabinet's config keeps backups on E:\\spindoctor: a backup of an XML
    that never parsed (LEDBlinky's own MinimizedMame.xml) is a faithful copy."""
    from types import SimpleNamespace

    from tests.harness.real_cabinet import RevertingSandbox
    broken = b"<?xml version='1.0'?><a/>\r\n<b/>"
    for area, rel in (("e", "spindoctor/backups/b1/LEDBlinky/x.xml"), ("root", "E/spindoctor/backups/x.xml"),
                      ("e", "Games/MAME/new.xml"), ("root", "Arcade/Databases/MAME/new.xml")):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(broken)
        fake = SimpleNamespace(_template=lambda _area: tmp_path / "template")
        found = RevertingSandbox._damage(fake, area, tmp_path, "added", rel)
        assert found == ([] if "spindoctor/" in rel else ["new XML does not parse"]), rel


@pytest.mark.parametrize("public", [True, False])
def test_failures_keep_cabinet_details_out_of_public_logs(monkeypatch, public):
    from tests import test_real_cabinet as real

    monkeypatch.setattr(real, "_PUBLIC_LOG", public)
    problems = ["CHANGED preset ledblinky prune --apply\n   now: [\"deleted Arcade/Databases/MAME/MAME.xml\"]"]
    with pytest.raises(pytest.fail.Exception) as failed:
        real._fail("Buttons or presets now do something different:", problems,
                   ["CHANGED preset ledblinky prune --apply"])
    text = str(failed.value)
    assert "ledblinky prune --apply" in text
    assert ("Arcade/Databases" in text) is not public
    real._fail("nothing", [], [])  # no problems: no failure


def test_putting_back_a_hardlinked_file_leaves_its_other_name_alone(tmp_path):
    """fav rebuild hardlinks a system's theme into Favorites. Putting the
    Favorites theme back must not rewrite the system's theme through the link."""
    import os
    from types import SimpleNamespace

    from tests.harness.real_cabinet import RevertingSandbox
    template, live = tmp_path / "template", tmp_path / "live"
    for root, fav in ((template, b"favorites theme"), (live, None)):
        (root / "Doom").mkdir(parents=True)
        (root / "Favorites").mkdir()
        (root / "Doom" / "default.zip").write_bytes(b"doom theme")
        if fav:
            (root / "Favorites" / "Doom.zip").write_bytes(fav)
    os.link(live / "Doom" / "default.zip", live / "Favorites" / "Doom.zip")  # what the command left
    fake = SimpleNamespace(_template=lambda _area: template, _relocate_one=lambda *_a: None)
    RevertingSandbox._restore(fake, {"root": live}, "root", "modified", "Favorites/Doom.zip")
    assert (live / "Favorites" / "Doom.zip").read_bytes() == b"favorites theme"
    assert (live / "Doom" / "default.zip").read_bytes() == b"doom theme"


def test_parts_split_every_button_and_preset_once():
    from tests.harness.baseline import in_part, restrict

    data = {
        "buttons": {"Home / Doctor / Run": {"dry": {"commands": [{"run": "spindoctor doctor"}]}},
                    "Home / Doctor / Run #2": {"dry": {"commands": [{"run": "spindoctor doctor --apply"}]}},
                    "Wheels / Sort": {"apply": {"commands": [{"run": "spindoctor sort --apply"}]}}},
        "presets": {"audit": {"run": "spindoctor audit"}, "media audit": {"run": "spindoctor media audit"},
                    "curate --dry-run": {"run": "spindoctor curate --dry-run"}},
        "preview_writes": {"Wheels / Sort": ["modified Arcade/x"]},
        "damaged_files": {"spindoctor sort --apply": ["x"], "spindoctor audit": ["y"]},
    }
    parts = [restrict(data, (i, 3)) for i in range(3)]
    for kind in ("buttons", "presets", "preview_writes", "damaged_files"):
        seen = [k for p in parts for k in p[kind]]
        assert sorted(seen) == sorted(data[kind]), kind
    assert in_part("Home / Doctor / Run", (0, 3)) == in_part("Home / Doctor / Run #2", (0, 3))
    assert restrict(data, None) is data


@pytest.mark.parametrize("raw,part", [("", None), ("0/4", (0, 4)), ("3/4", (3, 4))])
def test_part_comes_from_the_environment(monkeypatch, raw, part):
    from tests.harness import baseline

    monkeypatch.setenv(baseline.SHARD_ENV, raw)
    assert baseline.shard_from_env() == part


def test_a_part_out_of_range_is_refused(monkeypatch):
    from tests.harness import baseline

    monkeypatch.setenv(baseline.SHARD_ENV, "4/4")
    with pytest.raises(ValueError):
        baseline.shard_from_env()


def test_merging_the_parts_gives_back_the_whole():
    from tests.harness.baseline import merge_parts, restrict

    whole = {
        "buttons": {"A / B / C": {"dry": {"commands": [{"run": "spindoctor a"}]}},
                    "D / E / F": {"apply": {"commands": [{"run": "spindoctor d --apply"}]}}},
        "presets": {"audit": {"run": "spindoctor audit"}, "doctor": {"run": "spindoctor doctor"}},
        "preview_writes": {"A / B / C": ["modified Arcade/x"]},
        "damaged_files": {"spindoctor d --apply": ["x"]},
        "crashes": {},
    }
    parts = [restrict(whole, (i, 4)) for i in range(4)]
    assert merge_parts(parts) == whole


def test_a_buttons_filled_in_press_stays_in_its_part():
    from tests.harness.baseline import in_part

    for n in (2, 3, 4, 7):
        part = next((i, n) for i in range(n) if in_part("Media / Fetch / Fetch media", (i, n)))
        assert in_part("Media / Fetch / Fetch media [filled]", part)
        assert in_part("Media / Fetch / Fetch media [filled] #2", part)


def test_parts_split_by_recorded_times_take_about_as_long():
    from tests.harness.baseline import in_part, plan_parts

    seconds = {"migrate --apply": 600.0, "backup create": 500.0, "audit --all": 300.0, "doctor": 200.0}
    seconds.update({"button {}".format(i): 10.0 for i in range(40)})
    plan = plan_parts(seconds, 3)
    load = [sum(s for k, s in seconds.items() if plan[k] == i) for i in range(3)]
    assert max(load) - min(load) <= 10.0
    assert len({plan["migrate --apply"], plan["backup create"], plan["audit --all"]}) == 3
    # Every key in exactly one part; repeats and filled-in presses go with their button.
    for key in list(seconds) + ["button 3 #2", "button 3 [filled]"]:
        assert sum(in_part(key, (i, 3), plan) for i in range(3)) == 1
    assert in_part("button 3 [filled] #2", (plan["button 3"], 3), plan)
    # A button with no recorded time still lands in one part, by its name.
    assert sum(in_part("new button", (i, 3), plan) for i in range(3)) == 1


def test_the_split_by_times_is_the_same_on_every_machine():
    from tests.harness.baseline import plan_parts

    seconds = {"b": 5.0, "a": 5.0, "c": 5.0, "d": 1.0}
    assert plan_parts(seconds, 2) == plan_parts(dict(reversed(list(seconds.items()))), 2)


def test_without_recorded_times_the_parts_split_by_name(monkeypatch, tmp_path):
    from tests.harness import baseline

    (tmp_path / "Arcade").mkdir()
    monkeypatch.setenv("SPINDOCTOR_CABINET", str(tmp_path))
    assert baseline.plan_for((0, 4)) is None
    assert baseline.plan_for(None) is None
    (tmp_path / "seconds.json").write_text('{"doctor": 12.5, "fav rebuild": 3}', encoding="utf-8")
    assert sorted(baseline.plan_for((0, 2)).items()) == [("doctor", 0), ("fav rebuild", 1)]


def test_a_changed_entry_is_described_by_counts_without_names():
    from tests.harness.baseline import shape_of_change

    was = {"run": "spindoctor migrate", "exit": 0,
           "changes": ["added Staging/Games/Secret Wheel/ (120 files)", "deleted E/Roms/secret.zip",
                       "modified ~/.spindoctor/config.json"]}
    now = {"run": "spindoctor migrate", "exit": 1,
           "changes": ["added Staging/Games/Secret Wheel/ (100 files)", "modified ~/.spindoctor/config.json",
                       "added Hidden Name/x.ini"]}
    lines = shape_of_change(was, now)
    text = "\n".join(lines)
    assert "Secret" not in text and "secret" not in text and "Hidden" not in text
    assert "added Staging: 120 files in 1 lines, now 100 in 1; 1 only in the baseline, 1 only now: " \
           "how many files per folder (depth 3)" in lines
    assert "deleted E: 1 files in 1 lines, now 0 in 0; 1 only in the baseline, 0 only now: " \
           "lines missing (depth 2)" in lines
    assert any(line.startswith("added other: 0 files in 0 lines, now 1 in 1") for line in lines)
    assert "exit 0: baseline" in lines and "exit 1: now" in lines
    button = {"apply": {"outcome": "command", "commands": [dict(was)]}}
    assert any(line.startswith("[apply] added Staging") for line in
               shape_of_change(button, {"apply": {"outcome": "validation"}}))


def test_a_changed_entry_says_what_kind_of_difference_it_is():
    from tests.harness.baseline import shape_of_change

    def entry(*changes, run="spindoctor migrate --target <CAB>/Staging"):
        return {"run": run, "exit": 0, "changes": list(changes)}

    case = shape_of_change(entry("added Staging/Games/Wheel/x.ini"), entry("added Staging/games/Wheel/x.ini"))
    assert case == ["added Staging: 1 files in 1 lines, now 1 in 1; 1 only in the baseline, 1 only now: "
                    "letter case only (depth 3)"]
    dated = shape_of_change(entry("added Staging/log-20261227.txt"), entry("added Staging/log-20261228.txt"))
    assert dated[0].endswith("digits only (dates, numbers) (depth 1)")
    renamed = shape_of_change(entry("added Staging/a/b.ini"), entry("added Staging/c/d.ini"))
    assert renamed[0].endswith("names (same depths) (depth 2)")
    run = shape_of_change(entry(run="spindoctor migrate --target <CAB>/Staging"),
                          entry(run="spindoctor migrate --target <CAB>/staging"))
    assert run == ["command line: 1 only in the baseline, 1 only now: letter case only (depth 1)"]
    assert "Wheel" not in "".join(case) and "log" not in "".join(dated)


def test_only_the_named_buttons_and_presets_run_when_asked(monkeypatch, tmp_path):
    from tests.harness.baseline import in_part, restrict

    only = tmp_path / "only.txt"
    only.write_text("# trying a fix\nmigrate --target <PATH> --apply   # the plain one\nHome / Doctor / Run\n",
                    encoding="utf-8")
    data = {"buttons": {"Home / Doctor / Run": {}, "Home / Doctor / Run #2": {}, "Media / Fetch": {}},
            "presets": {"migrate --target <PATH> --apply": {"run": "a"}, "doctor": {"run": "b"}},
            "preview_writes": {}, "damaged_files": {"a": ["x"], "b": ["y"]}}
    monkeypatch.setenv("SPINDOCTOR_CABINET_ONLY", str(only))
    whole = restrict(data, None)
    assert sorted(whole["buttons"]) == ["Home / Doctor / Run", "Home / Doctor / Run #2"]
    assert list(whole["presets"]) == ["migrate --target <PATH> --apply"]
    assert whole["damaged_files"] == {"a": ["x"]}
    assert not any(in_part("doctor", (i, 3)) for i in range(3))
    assert sum(in_part("migrate --target <PATH> --apply", (i, 3)) for i in range(3)) == 1
    # A file that isn't there (no selection on the branch) means everything.
    monkeypatch.setenv("SPINDOCTOR_CABINET_ONLY", str(tmp_path / "missing.txt"))
    assert restrict(data, None) is data and in_part("doctor", (0, 1))


def test_the_private_details_list_only_the_lines_that_differ():
    from tests.harness.baseline import lines_of_change

    was = {"run": "spindoctor migrate", "exit": 0, "changes": ["added Staging/a.ini", "deleted E/b.zip"]}
    now = {"run": "spindoctor migrate", "exit": 1, "changes": ["added Staging/A.ini", "deleted E/b.zip"]}
    assert lines_of_change(was, now) == ["- added Staging/a.ini", "- exit 0", "+ added Staging/A.ini", "+ exit 1"]
    button = {"apply": {"outcome": "command", "commands": [was]}}
    other = {"apply": {"outcome": "validation", "validation": "Pick a folder first"}}
    assert lines_of_change(button, other) == [
        "- [apply] added Staging/a.ini", "- [apply] deleted E/b.zip", "- [apply] exit 0",
        "- [apply] outcome command", "- [apply] run spindoctor migrate",
        "+ [apply] exit ", "+ [apply] outcome validation", '+ [apply] validation: "Pick a folder first"']


def _part_file(tmp_path, i, n, buttons, presets, seconds):
    import json

    path = tmp_path / "part{}.json".format(i)
    path.write_text(json.dumps({
        "buttons": buttons, "presets": presets, "crashes": {}, "outputs": {"x": "tail"},
        "preview_writes": {}, "damaged_files": {}, "environment": "ffmpeg=no",
        "seconds": seconds, "phases": {"part {}/{}".format(i, n): {"run the commands": 1.0}}}), encoding="utf-8")
    return path


def test_ci_parts_merge_into_the_baseline_and_its_times(tmp_path):
    import json

    from tests.harness.baseline import baseline_text, merge_into

    a = _part_file(tmp_path, 0, 2, {"B / one": {"dry": {"outcome": "command"}}}, {"doctor": {"run": "d", "exit": 0}},
                   {"B / one": 2.0, "doctor": 30.5})
    b = _part_file(tmp_path, 1, 2, {"B / two": {"dry": {"outcome": "validation"}}}, {}, {"B / two": 1.0})
    out = tmp_path / "out"
    merge_into(out, [a, b])
    written = json.loads((out / "baseline.json").read_text(encoding="utf-8"))
    assert sorted(written["buttons"]) == ["B / one", "B / two"] and list(written["presets"]) == ["doctor"]
    assert "outputs" not in written and "seconds" not in written and "phases" not in written
    assert written["environment"] == "ffmpeg=no"
    assert json.loads((out / "seconds.json").read_text(encoding="utf-8")) == {"B / one": 2.0, "B / two": 1.0,
                                                                                "doctor": 30.5}
    # The same text --write produces from one whole observation.
    whole = dict(written, outputs={}, seconds={}, phases={"whole": {}})
    assert (out / "baseline.json").read_text(encoding="utf-8") == baseline_text(whole)[0]


def test_merging_ci_parts_refuses_a_missing_or_repeated_part(tmp_path):
    from tests.harness.baseline import merge_into

    a = _part_file(tmp_path, 0, 3, {}, {}, {})
    b = _part_file(tmp_path, 1, 3, {}, {}, {})
    with pytest.raises(SystemExit, match="every part"):
        merge_into(tmp_path / "out", [a, b])
    with pytest.raises(SystemExit, match="every part"):
        merge_into(tmp_path / "out", [a, a, b])


def test_listxml_caches_read_the_same_from_any_copy_of_the_cabinet():
    from spindoctor import ledblinky

    lines = set()
    for copy in ("slot01", "slot02", "slot03"):
        name = ledblinky.listxml_cache_path("D:/work/{}/Cabinet/Arcade/Emulators/MAME/mame64.exe".format(copy)).name
        lines.add(normalize_change("added", "Staging/b/Settings/mame_listxml_cache/" + name))
    assert lines == {"added Staging/b/Settings/mame_listxml_cache/mame64-<PATH-HASH>.xml"}
    # Hashes that are mostly digits no longer read as timestamps.
    assert normalize_change("added", "~/.spindoctor/mame_listxml_cache/mame64-12345678.xml") == \
        "added ~/.spindoctor/mame_listxml_cache/mame64-<PATH-HASH>.xml"


def _observation(buttons=None, presets=None, commands=None):
    return {"buttons": buttons or {}, "presets": presets or {}, "commands": commands or {}}


def test_recheck_keeps_a_match_from_a_new_copy_and_says_what_differed_first():
    from tests.harness.baseline import recheck

    pinned = _observation(presets={"backup info": {"run": "spindoctor backup info", "exit": 0, "changes": ["added X/ (14 files)"]},
                                   "doctor": {"exit": 0, "changes": []}})
    first = _observation(presets={"backup info": {"run": "spindoctor backup info", "exit": 0, "changes": ["added X/ (13 files)"]},
                                  "doctor": {"exit": 0, "changes": []}},
                         commands={("presets", "backup info"): [4], ("presets", "doctor"): [7]})
    asked = []

    def again(commands):
        asked.append(commands)
        return _observation(presets={"backup info": {"run": "spindoctor backup info", "exit": 0, "changes": ["added X/ (14 files)"]},
                                     "doctor": {"exit": 0, "changes": []}})

    matched, first_try = recheck(first, pinned, again)
    assert asked == [[4]]  # only the one that differed runs again
    assert matched == ["backup info"]
    assert first["presets"]["backup info"] == pinned["presets"]["backup info"]
    assert first_try["backup info"] == ["- added X/ (14 files)", "+ added X/ (13 files)"]


def test_recheck_reports_a_change_that_happens_again():
    from tests.harness.baseline import recheck

    pinned = _observation(buttons={"Wheels / Build": {"apply": {"exit": 0}}})
    first = _observation(buttons={"Wheels / Build": {"apply": {"exit": 1}}},
                         commands={("buttons", "Wheels / Build"): [2]})
    matched, first_try = recheck(first, pinned, lambda commands: _observation(
        buttons={"Wheels / Build": {"apply": {"exit": 1}}}))
    assert (matched, first_try) == ([], {})
    assert first["buttons"]["Wheels / Build"] == {"apply": {"exit": 1}}


def test_recheck_leaves_new_buttons_and_many_changes_alone():
    from tests.harness import baseline

    def never(commands):
        raise AssertionError("nothing should run again")

    # A button the baseline doesn't have is a real change.
    first = _observation(buttons={"New / Button": {"apply": {"exit": 0}}},
                         commands={("buttons", "New / Button"): [0]})
    assert baseline.recheck(first, _observation(), never) == ([], {})
    # Too many at once is a real change too.
    many = {"p{}".format(i): {"exit": 1} for i in range(baseline.RECHECK_LIMIT + 1)}
    first = _observation(presets=many, commands={("presets", k): [i] for i, k in enumerate(many)})
    pinned = _observation(presets={k: {"exit": 0} for k in many})
    assert baseline.recheck(first, pinned, never) == ([], {})


def test_the_presets_that_start_with_a_backup_go_in_one_part_at_their_shared_cost():
    from tests.harness.baseline import plan_parts, shares_backup

    shared = ["backup info --backup <PATH>", "diff <BACKUP_FOLDER>", "diff <BACKUP_FOLDER> --component roms"]
    assert all(shares_backup(k) for k in shared)
    assert not shares_backup("backup create --target <PATH> --apply")
    assert not shares_backup("migrate --undo latest --apply")
    seconds = {k: 400.0 for k in shared}
    seconds.update({"backup create --target <PATH> --apply": 300.0, "doctor": 500.0, "audit": 450.0})
    plan = plan_parts(seconds, 2)
    assert len({plan[k] for k in shared}) == 1
    # 3 x 400 counts as one 300-second backup plus three 100-second commands: 600.
    # doctor and audit then fill the other part (950), so the 300-second backup
    # goes with the group (900); counted at 1200, the group would get nothing more.
    assert plan["doctor"] == plan["audit"] != plan[shared[0]]
    assert plan["backup create --target <PATH> --apply"] == plan[shared[0]]


def test_a_chain_that_starts_with_the_backup_presets_backup_is_recognized():
    import json

    from tests.harness.real_cabinet import backup_setup

    make = json.dumps(["spindoctor", "backup", "create", "--target", "C:/x/Staging", "--apply"])
    then = json.dumps(["spindoctor", "diff", "<NEWEST:root:Staging/spindoctor-backup-*>"])
    assert backup_setup([make, then]) == ["backup", "create", "--target", "C:/x/Staging", "--apply"]
    assert backup_setup([make]) is None  # the backup is the command itself, not a setup step
    assert backup_setup([json.dumps(["spindoctor", "backup", "create", "--target", "C:/x"]), then]) is None
    assert backup_setup([json.dumps(["spindoctor", "migrate", "--target", "C:/x", "--apply"]), then]) is None
