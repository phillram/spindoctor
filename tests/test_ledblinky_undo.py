"""The automatic copies of LEDBlinky's files: what each was made before, and putting one back."""
import json
import re
from pathlib import Path

import pytest
from click import unstyle
from click.testing import CliRunner

from spindoctor import ledblinky as lb
from spindoctor.cli import cli
from spindoctor.config import Config

XML = """<?xml version="1.0"?>
<dat>
  <emulator emuname="Atari_2600" emuDesc="">
    <controlGroup groupName="DEFAULT" voice="">
      <player number="1">
        <control name="P1_BUTTON1" voice="" alwaysActive="0" color="Red" inputCodes="KEYCODE_A" />
      </player>
    </controlGroup>
  </emulator>
</dat>
"""
COLORS = "[pacman]\nP1_BUTTON1=Red\n"
RGB = "[Colors]\nRed=48,0,0\nBlue=0,0,48\n"
SETTINGS = "[FEOptions]\nFELWAFile=\n[GameOptions]\nGamePlayLWAFile=<Random>\n"


@pytest.fixture(params=["backup folder", "beside the files"])
def config(request, tmp_path, monkeypatch):
    led = tmp_path / "LEDBlinky"
    led.mkdir()
    for name, text in (("LEDBlinkyControls.xml", XML), ("Colors.ini", COLORS), ("Color-RGB.ini", RGB),
                       ("Settings.ini", SETTINGS)):
        (led / name).write_text(text, encoding="utf-8")
    config = Config(ledblinky_dir=str(led), hyperspin_dir=str(tmp_path),
                    backup_dir=str(tmp_path / "backups") if request.param == "backup folder" else "")
    monkeypatch.setattr("spindoctor.cli.load_config", lambda: config)
    return config


def _read(config):
    return {path.name: path.read_bytes() for path in Path(config.ledblinky_dir).iterdir()
            if path.suffix in (".ini", ".xml")}


def _undo(*args):
    result = CliRunner().invoke(cli, ["ledblinky", "undo", *args])
    return result.exit_code, " ".join(unstyle(result.output).split())


def _titles(config):
    return [entry.before for entry in lb.undo_entries(config)]


def test_each_copy_says_what_it_was_made_before(config):
    assert lb.undo_entries(config) == []
    lb.unify_colors(config, "Blue", dry_run=False)
    lb.scale_colors_brightness(config, 50, dry_run=False)
    lb.patch_ledblinky_settings(config, game_play_lwa_file="", dry_run=False)
    assert _titles(config) == ["Animations", "Brightness 50%", "One color: Blue (every wheel)"]
    both = lb.undo_entries(config)[-1]                   # one change, both its files
    assert sorted(path.name for path, _copy in both.files) == ["Colors.ini", "LEDBlinkyControls.xml"]
    assert re.fullmatch(r'\d+ \w+ \d\d:\d\d, before "One color: Blue \(every wheel\)"', both.title)


def test_undo_puts_the_files_of_one_change_back_and_can_be_undone(config):
    before = _read(config)
    lb.unify_colors(config, "Blue", dry_run=False)
    changed = _read(config)
    code, out = _undo("latest")
    assert code == 0 and "Would put back" in out and _read(config) == changed
    code, out = _undo("latest", "--apply")
    assert code == 0 and "Put back" in out and _read(config) == before
    assert _titles(config)[0].startswith("Put back the copy of")
    _undo("latest", "--apply")
    assert _read(config) == changed


def test_a_change_of_several_steps_goes_back_to_before_the_first(config):
    before = _read(config)
    with lb.one_change("Set up lights"):
        lb.unify_colors(config, "Blue", dry_run=False)
        lb.scale_colors_brightness(config, 50, dry_run=False)
        lb.unify_colors(config, "Red", dry_run=False)
    (entry,) = lb.undo_entries(config)
    assert len(entry.files) == len({path for path, _copy in entry.files})
    lb.put_back(config, entry.id, dry_run=False)
    assert _read(config) == before


def test_two_changes_in_one_second_stay_apart(config):
    for color in ("Blue", "Red", "Blue"):
        lb.unify_colors(config, color, dry_run=False)
    assert _titles(config) == [f"One color: {color} (every wheel)" for color in ("Blue", "Red", "Blue")]


def test_older_copies_show_their_time_and_file(config):
    """Copies made before there was a record, and those of a damaged one."""
    lb.unify_colors(config, "Blue", dry_run=False)
    folder = lb.undo_entries(config)[0].files[0][1].parent
    (folder / lb.COPIES_RECORD).write_text("{broken", encoding="utf-8")
    (folder / "Colors.ini.20200102_030405.bak").write_text("[old]\nP1_BUTTON1=Red\n", encoding="utf-8")
    entries = lb.undo_entries(config)
    assert [entry.before for entry in entries] == ["", "", ""]
    assert entries[-1].title == "2 Jan 2020 03:04 (Colors.ini)"
    code, _out = _undo("Colors.ini.20200102_030405.bak", "--apply")
    assert code == 0 and _read(config)["Colors.ini"].startswith(b"[old]")


def test_a_menus_settings_never_go_over_ledblinkys_own(config, tmp_path):
    """`ledblinky fix` keeps its copies of HyperSpin's Settings.ini files in the same folder."""
    menu = tmp_path / "Menu" / "Search" / "Settings.ini"
    menu.parent.mkdir(parents=True)
    hook = b"[Main]\r\nStart_Hyperspin_Process=C:\\LEDBlinky\\LEDBlinky.exe 1\r\n"
    menu.write_bytes(hook)
    lb.apply_fix(config)
    (entry,) = lb.undo_entries(config)
    assert entry.before == "Search menu fix" and [path for path, _copy in entry.files] == [menu]
    lb.put_back(config, entry.id, dry_run=False)
    assert menu.read_bytes() == hook and _read(config)["Settings.ini"] == SETTINGS.encode()
    if config.backup_dir:       # one with no note can't be told apart from another menu's
        (tmp_path / "backups" / "LEDBlinky" / lb.COPIES_RECORD).unlink()
        assert lb.undo_entries(config) == []


def test_copies_are_found_after_the_cabinet_moved(config, tmp_path, tmp_path_factory):
    lb.unify_colors(config, "Blue", dry_run=False)
    moved = tmp_path_factory.mktemp("other drive") / "Cab"
    tmp_path.rename(moved)
    config.ledblinky_dir = str(moved / "LEDBlinky")
    config.backup_dir = config.backup_dir and str(moved / "backups")
    assert _titles(config) == ["One color: Blue (every wheel)"]


def test_undo_changes_nothing_when_a_file_cant_be_written(config, monkeypatch):
    lb.unify_colors(config, "Blue", dry_run=False)
    changed = _read(config)
    real = lb.atomic_write_bytes

    def locked(path, data):
        if Path(path).name == "Colors.ini" and data == COLORS.encode():
            raise PermissionError(13, "in use", str(path))
        real(path, data)
    monkeypatch.setattr(lb, "atomic_write_bytes", locked)
    code, out = _undo("latest", "--apply")
    assert code == 1 and "Nothing was changed" in out and _read(config) == changed


def test_undo_lists_and_refuses(config):
    assert "no automatic copies yet" in _undo()[1]
    lb.scale_colors_brightness(config, 50, dry_run=False)
    assert "Brightness 50%" in _undo()[1]
    (listed,) = json.loads(CliRunner().invoke(cli, ["ledblinky", "undo", "--json"]).output)
    assert listed["before"] == "Brightness 50%" and listed["files"][0]["file"].endswith("Color-RGB.ini")
    for args in (["nonsense", "--apply"], ["--apply"]):
        assert _undo(*args)[0] == 1
