"""The diff CLI must inspect the selected backup, not its former location."""
import json
import os

import pytest
from click.testing import CliRunner

from spindoctor.cli import cli
from tests.helpers import write_bytes


@pytest.mark.parametrize("original_present", [False, True])
def test_diff_uses_relocated_snapshot(tmp_path, original_present):
    live = tmp_path / "live"
    live.mkdir()
    original = tmp_path / "original" / "Games"
    if original_present:
        original.mkdir(parents=True)
    selected = tmp_path / "selected"
    write_bytes(selected / "Games" / "only-in-selected.zip", b"saved")
    (selected / "manifest.json").write_text(json.dumps({
        "version": 1,
        "items": [{"component": "roms", "src": str(live), "dest": str(original)}],
    }), encoding="utf-8")

    result = CliRunner().invoke(cli, ["diff", str(selected)])
    assert result.exit_code == 0, result.output
    assert "only-in-selected.zip" in result.output
    assert "Backup path not found" not in result.output
    assert "No differences found" not in result.output


@pytest.mark.parametrize("missing", ["live", "snapshot"])
def test_diff_does_not_report_clean_when_comparison_is_skipped(tmp_path, missing):
    live = tmp_path / "live"
    selected = tmp_path / "selected"
    selected.mkdir()
    if missing != "live":
        live.mkdir()
    if missing != "snapshot":
        (selected / "Games").mkdir()
    (selected / "manifest.json").write_text(json.dumps({
        "version": 1,
        "items": [{
            "component": "roms", "src": str(live), "dest": str(selected / "Games"),
        }],
    }), encoding="utf-8")

    result = CliRunner().invoke(cli, ["diff", str(selected)])
    assert "No differences found" not in result.output
    assert "incomplete" in result.output.lower()


def _path_index(root):
    """The Path-based index diff used before: the reference for _diff_index."""
    out = {}
    for p in root.rglob("*"):
        if p.is_file():
            st = p.stat()
            out[p.relative_to(root)] = (st.st_size, int(st.st_mtime))
    return out


def test_diff_index_finds_matches_and_sorts_as_paths_do(tmp_path):
    import os

    from spindoctor.cli import _diff_index, _diff_order

    live, snap = tmp_path / "live", tmp_path / "snap"
    names = ["a b/x.ini", "a/x.ini", "a/Y.ini", "a-b.ini", "Z/deep/er/f.png", "z.txt", "Media/Wheel/Game (USA).png"]
    for n in names:
        write_bytes(live / n, n.encode())
        write_bytes(snap / n, n.encode())
    write_bytes(live / "only live" / "new.zip", b"1")
    write_bytes(snap / "only snap.zip", b"2")
    write_bytes(live / "a" / "x.ini", b"changed size")
    for root in (live, snap):
        for p in root.rglob("*"):
            if p.is_file():
                os.utime(p, (1_000_000_000, 1_000_000_000))

    new_live, new_snap = _diff_index(live), _diff_index(snap)
    old_live, old_snap = _path_index(live), _path_index(snap)
    assert sorted(str(p) for p in old_live) == sorted(v[0] for v in new_live.values())
    assert [str(p) for p in sorted(old_live)] == [new_live[k][0] for k in sorted(new_live, key=_diff_order)]
    old_modified = sorted(k for k in set(old_live) & set(old_snap) if old_live[k] != old_snap[k])
    new_modified = [new_live[k][0] for k in sorted(set(new_live) & set(new_snap), key=_diff_order)
                    if new_live[k][1] != new_snap[k][1]]
    assert [str(p) for p in old_modified] == new_modified == [os.path.join("a", "x.ini")]


@pytest.mark.skipif(__import__("os").name != "nt", reason="letter case only matches on Windows")
def test_diff_matches_a_file_whose_name_changed_case_as_before(tmp_path):
    live, selected = tmp_path / "live", tmp_path / "selected"
    write_bytes(live / "Mario.zip", b"same")
    write_bytes(selected / "Games" / "mario.zip", b"same")
    import os
    os.utime(live / "Mario.zip", (1_000_000_000, 1_000_000_000))
    os.utime(selected / "Games" / "mario.zip", (1_000_000_000, 1_000_000_000))
    (selected / "manifest.json").write_text(json.dumps({
        "version": 1, "items": [{"component": "roms", "src": str(live), "dest": ""}],
    }), encoding="utf-8")
    result = CliRunner().invoke(cli, ["diff", str(selected)])
    assert result.exit_code == 0, result.output
    assert "No differences found" in result.output


def test_diff_shows_only_what_a_backup_is_meant_to_hold(tmp_path, config_home, monkeypatch):
    """Media sits in HyperSpin's folder, and the running GUI's lock in SpinDoctor's."""
    from spindoctor import backup
    from spindoctor.config import Config

    monkeypatch.setattr(backup, "CONFIG_DIR", config_home)
    hyperspin = tmp_path / "HyperSpin"
    for path in ("HyperSpin.exe", "Media/MAME/a.png", "Databases/MAME/MAME.xml"):
        write_bytes(hyperspin / path, b"x")
    write_bytes(config_home / "gui.lock", b"x")
    write_bytes(config_home / "favorites.json", b"{}")
    config = Config(hyperspin_dir=str(hyperspin))
    root = backup.apply_backup(
        backup.plan_backup(config, tmp_path / "out", ["hyperspin-app", "settings"]), config)
    assert "No differences found" in CliRunner().invoke(cli, ["diff", str(root)]).output

    write_bytes(hyperspin / "Settings" / "new.ini", b"x")
    assert "new.ini" in CliRunner().invoke(cli, ["diff", str(root)]).output


def test_diff_after_a_drive_change_uses_the_folder_in_the_settings(tmp_path, config_home):
    from spindoctor.config import Config, save_config

    for folder, times in ((tmp_path / "new", 1_600_000_001), (tmp_path / "saved" / "Games", 1_600_000_000)):
        for name in ("same.zip", "changed.zip"):
            write_bytes(folder / name, b"x")
            os.utime(folder / name, (times, times))     # a FAT drive rounds to two seconds
    os.utime(tmp_path / "new" / "changed.zip", (1_600_000_010, 1_600_000_010))
    (tmp_path / "saved" / "manifest.json").write_text(json.dumps({
        "items": [{"component": "roms", "src": str(tmp_path / "gone"), "dest": "x"},
                  {"component": "settings", "src": str(tmp_path / "gone"), "dest": "x"}]}), encoding="utf-8")
    save_config(Config(roms_dir=str(tmp_path / "new")))

    for name in ("roms", "games"):
        output = " ".join(CliRunner().invoke(cli, ["diff", str(tmp_path / "saved"), "--component", name]).output.split())
        assert "is gone, so this is compared with" in output
        assert "~ changed.zip" in output and "same.zip" not in output
