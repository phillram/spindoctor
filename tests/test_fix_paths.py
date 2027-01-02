"""Changing an old folder or drive letter in every settings file that names it."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from click.testing import CliRunner

import spindoctor.migrate as migrate_mod
from spindoctor import fix_paths
from spindoctor.cli import cli
from spindoctor.config import load_config, save_config
from spindoctor.fix_paths import path_mapper
from tests.harness.cabinet import build_cabinet, write_config


@pytest.fixture(autouse=True)
def records(config_home, monkeypatch):
    monkeypatch.setattr(migrate_mod, "MIGRATIONS_DIR", config_home / "migrations")
    return config_home / "migrations"


@pytest.fixture
def moved(tmp_path):
    """A cabinet whose folder the user renamed, while every setting still names the old one."""
    cab = build_cabinet(tmp_path / "Arcade")
    write_config(cab, system_overrides={"MAME": {"rom_path": f"{cab.roms / 'MAME'}|{tmp_path / 'More'}"}})
    cab.root.rename(tmp_path / "NewCab")
    cab.root = tmp_path / "NewCab"
    return cab


def _run(*args, command="fix-paths"):
    return CliRunner().invoke(cli, [command, *map(str, args)], env={"COLUMNS": "400"})


def _write(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return path


def _held(folder):
    return {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}


@pytest.mark.parametrize("old,new,text,expected", [
    (r"D:\Arcade", r"E:\NewCab", r"D:\Arcade\ROMs\MAME", r"E:\NewCab\ROMs\MAME"),
    (r"D:\Arcade", r"E:\NewCab", r"d:/ARCADE/ROMs", "E:/NewCab/ROMs"),
    (r"D:\Arcade", r"E:\NewCab", r"D:\Arcade", r"E:\NewCab"),
    (r"D:\Arcade", r"E:\NewCab", r'"D:\Arcade\a.exe" -rompath "D:\Arcade"|D:\Arcade\b',
     r'"E:\NewCab\a.exe" -rompath "E:\NewCab"|E:\NewCab\b'),
    # Another folder, whose name only starts the same.
    (r"D:\Arcade", r"E:\NewCab", r"D:\Arcade2\ROMs|D:\Arcade 2|D:\Arcades", None),
    (r"D:\Arcade", r"E:\NewCab", r"C:\D\Arcade\x|..\Arcade\x|http://Arcade/x", None),
    ("D:\\", "E:\\", r"D:\Arcade|d:/x", r"E:\Arcade|E:/x"),
    # A disc drive, or a path from whichever folder is current.
    ("D:\\", "E:\\", "D:", None),
    ("D:\\", "E:\\", "D:Arcade", None),
    (r"D:\Arcade", "E:\\", r"D:\Arcade\ROMs|D:\Arcade", "E:\\ROMs|E:\\"),
    # Moved into a folder of its own drive: a second run changes nothing more.
    ("D:\\", r"D:\Arcade", r"D:\ROMs|D:\Arcade\Emus", r"D:\Arcade\ROMs|D:\Arcade\Emus"),
    (r"\\NAS\Arcade", "Z:\\", r"\\nas\arcade\ROMs", r"Z:\ROMs"),
    (r"D:\Arcade (1.0)", r"E:\$1 \g<0>", r"D:\Arcade (1.0)\x|D:\Arcade (1a0)", r"E:\$1 \g<0>\x|D:\Arcade (1a0)"),
])
def test_only_whole_folder_names_change(old, new, text, expected):
    assert path_mapper([(old, new)])(text) == (expected or text)


def test_drive_letters_can_be_swapped_in_one_run():
    assert path_mapper([("D:\\", "E:\\"), ("E:\\", "D:\\")])(r"D:\a|E:\b") == r"E:\a|D:\b"


def test_the_preview_names_every_line_and_changes_nothing(moved, tmp_path):
    before = _held(tmp_path)

    result = _run("--from", tmp_path / "Arcade", "--to", moved.root)

    assert result.exit_code == 0, result.output
    assert _held(tmp_path) == before
    ini = moved.rocketlauncher / "Settings" / "Global Emulators.ini"
    line = next(n for n, text in enumerate(ini.read_text(encoding="utf-8").splitlines(), 1) if "epsxe.exe" in text)
    shown = result.output[result.output.index(str(ini)):]
    old, new = tmp_path / "Arcade" / "Emulators", moved.root / "Emulators"
    assert f"line {line}, Emu_Path: {old}" in shown and f"→ {new}" in shown
    assert f"roms_dir: {tmp_path / 'Arcade' / 'ROMs'} → {moved.roms}" in result.output
    assert "Not checked: the emulators' own settings" in result.output and "--apply" in result.output


def test_every_settings_file_changes_and_undo_takes_it_back(moved, tmp_path, records):
    old = tmp_path / "Arcade"
    config = load_config()
    hs, rl = moved.hyperspin, moved.rocketlauncher
    with (hs / "Settings" / "Settings.ini").open("ab") as settings:
        settings.write(f"[Startup Program]\r\nExecutable=Startup Script.exe\r\n"
                       f"Working_Directory={old / 'HyperSpin' / 'Startup Script'}\r\n".encode())
    for path in (hs / "Menu" / "Genre" / "Settings.ini", hs / "Startup Script" / "Startup Script.ini",
                 rl / "Settings" / "RocketLauncher.ini", rl / "Settings" / "MAME" / "Games.ini",
                 rl / "Modules" / "MAME" / "MAME.ini", rl / "Modules" / "PCLauncher" / "PC.ini",
                 moved.ledblinky / "Settings.ini"):
        _write(path, f"[Startup]\r\nProgram={old / 'Emulators' / 'a.exe'}\r\n".encode())
    before = _held(tmp_path)

    result = _run("--from", old, "--to", moved.root, "--apply")

    assert result.exit_code == 0, result.output
    after = {path: raw for path, raw in _held(moved.root).items() if "Backups" not in path.parts}
    assert not [path for path, raw in after.items() if str(old).encode() in raw]
    now = load_config()
    assert (now.roms_dir, now.rocketlauncher_dir) == (str(moved.roms), str(rl))
    assert now.system_overrides["MAME"]["rom_path"] == f"{moved.roms / 'MAME'}|{tmp_path / 'More'}"
    backup = next((moved.root / "Backups").glob("old-paths-*"))
    changed = {path for path, raw in after.items() if raw != before[path]}
    assert len(changed) > 8
    kept = {entry["original"]: (backup / entry["backup"]).read_bytes()
            for entry in json.loads((backup / "manifest.json").read_text(encoding="utf-8"))["files"]}
    assert {Path(name) for name in kept} >= changed and all(before[Path(name)] == raw for name, raw in kept.items())

    again = _run("--from", old, "--to", moved.root, "--apply")
    assert again.exit_code == 0 and "No setting names the old folder" in again.output
    assert len(list(records.glob("*.json"))) == 1

    undone = _run("--undo", "latest")

    assert undone.exit_code == 0, undone.output
    assert {path: raw for path, raw in _held(moved.root).items() if "Backups" not in path.parts} == {
        path: raw for path, raw in before.items() if moved.root in path.parents}
    assert load_config() == config and not list(records.glob("*.json"))


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "cp1252"])
def test_only_the_path_changes_in_a_file(moved, tmp_path, encoding):
    """Comments, spacing, mixed line ends, a doubled key, and letters in any encoding stay."""
    text = ("; was {0}\r\n[Pokémon]\r\n  Emu_Path =  {0}\\a.exe  \r\n; é\nEmu_Path={0}\\b.exe\n\r\n"
            "Skipchecks=false\r\n#Old={0}\r\nLast={0}")
    ini = moved.rocketlauncher / "Settings" / "Pokémon" / "Emulators.ini"
    old, new = tmp_path / "Arcade", moved.root
    _write(ini, text.format(old).encode(encoding))

    assert _run("--from", old, "--to", new, "--apply").exit_code == 0

    expected = text.format(new).replace(f"; was {new}", f"; was {old}").replace(f"#Old={new}", f"#Old={old}")
    assert ini.read_bytes() == expected.encode(encoding)


def test_what_is_left_alone_is_listed_with_the_reason(moved, tmp_path):
    settings = moved.rocketlauncher / "Settings"
    _write(settings / "PC.ini", b"[Settings]\nRom_Path=D:\\PCGames\\Doom\n[a]\nEmu_Path=..\\Emulators\\MAME\\mame.exe\n"
                                b"[b]\nEmu_Path=..\\Gone\\b.exe\n")
    damaged = _write(settings / "Damaged.ini", b"\xff\xfe[\x00a")

    result = _run("--from", tmp_path / "Arcade", "--to", moved.root)

    left = result.output[result.output.index("Left as they are"):]
    assert "D:\\PCGames, which isn't there now: 1 path(s), such as D:\\PCGames\\Doom" in left
    assert "Paths such as ..\\Emulators\\MAME\\mame.exe: 3." in left
    assert "1 of those lead to nothing, such as ..\\Gone\\b.exe" in left
    assert f"{damaged}: it is damaged" in left


def test_a_whole_drive_changes_at_once(moved, tmp_path):
    _run("--from", tmp_path / "Arcade", "--to", moved.root, "--apply")
    settings = moved.rocketlauncher / "Settings"
    ini = _write(settings / "PC.ini", b"[Settings]\nRom_Path=D:\\PCGames\\Doom|D:\\\nVirtualDrive=D:\n")

    output = _run("--from", "D:", "--to", "E:", "--apply").output

    assert "D:\\ → E:\\\n" in output and "Rom_Path: D:\\PCGames\\Doom|D:\\ → E:\\PCGames\\Doom|E:\\\n" in output
    assert "Only a drive letter: 1, such as D:" in output
    assert ini.read_bytes() == b"[Settings]\nRom_Path=E:\\PCGames\\Doom|E:\\\nVirtualDrive=D:\n"


def test_a_file_that_cant_be_changed_doesnt_stop_the_rest(moved, tmp_path, monkeypatch, records):
    write = fix_paths.atomic_write_bytes
    locked = moved.rocketlauncher / "Settings" / "Global Emulators.ini"
    before = locked.read_bytes()

    def in_use(path, data):
        if path == locked:
            raise PermissionError(13, "in use", str(path))
        write(path, data)
    args = ("--from", tmp_path / "Arcade", "--to", moved.root, "--apply")
    with monkeypatch.context() as patch:
        patch.setattr(fix_paths, "atomic_write_bytes", in_use)
        result = _run(*args)
        assert result.exit_code == 1 and str(locked) in result.output
        assert locked.read_bytes() == before and load_config().roms_dir == str(moved.roms)
    assert _run(*args).exit_code == 0
    assert str(tmp_path / "Arcade").encode() not in locked.read_bytes()
    assert len(list(records.glob("fix-paths-*.json"))) == 2

    with monkeypatch.context() as patch:
        patch.setattr(fix_paths, "atomic_write_bytes", in_use)
        assert _run("--undo", "latest").exit_code == 1
    assert _run("--undo", "latest").exit_code == 0
    assert locked.read_bytes() == before


def test_nothing_changes_when_the_backup_cant_be_made(moved, tmp_path, monkeypatch):
    before = _held(tmp_path)

    def full(*_args):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(shutil, "copy2", full)

    result = _run("--from", tmp_path / "Arcade", "--to", moved.root, "--apply")

    assert result.exit_code == 1 and "Nothing was changed" in result.output
    assert _held(tmp_path) == before


def test_the_backup_can_be_put_back_by_hand(moved, tmp_path):
    before = {path: raw for path, raw in _held(tmp_path).items() if path.suffix in (".ini", ".json")}
    _run("--from", tmp_path / "Arcade", "--to", moved.root, "--apply")
    backup = next((moved.root / "Backups").glob("old-paths-*"))

    assert _run(backup, "--apply", command="scrub-restore").exit_code == 0

    assert {path: path.read_bytes() for path in before} == before


def test_undo_keeps_a_path_that_was_changed_since(moved, tmp_path):
    assert _run("--from", tmp_path / "Arcade", "--to", moved.root, "--apply").exit_code == 0
    ini = moved.rocketlauncher / "Settings" / "Global Emulators.ini"
    text = ini.read_text(encoding="utf-8")
    ini.write_text("; a new first line\n" + text.replace(str(moved.emulators / "MAME"), str(tmp_path / "Mine")),
                   encoding="utf-8")
    config = load_config()
    config.emulators_dir = str(tmp_path / "Mine")
    save_config(config)

    assert _run("--undo", "latest").exit_code == 0

    assert str(tmp_path / "Mine") in ini.read_text(encoding="utf-8")
    assert str(tmp_path / "Arcade" / "Emulators" / "ePSXe") in ini.read_text(encoding="utf-8")
    assert load_config().emulators_dir == str(tmp_path / "Mine")
    assert load_config().roms_dir == str(tmp_path / "Arcade" / "ROMs")


@pytest.mark.parametrize("args,said", [
    (("--from", "D:"), "one of each"),
    (("--from", "Arcade", "--to", "E:"), "isn't a full folder path"),
    (("--from", "d:", "--to", "D:\\"), "are the same"),
    (("--undo", "latest"), "No fix-paths run"),
])
def test_what_cant_work_is_refused(args, said):
    result = _run(*args)
    assert result.exit_code == 1 and said in result.output


def test_a_folder_that_isnt_there_gives_a_warning(moved, tmp_path):
    result = _run("--from", tmp_path / "Arcade", "--to", tmp_path / "Elsewhere", "--apply")
    assert f"{tmp_path / 'Elsewhere'} doesn't exist" in result.output
    # The programs' folders are in neither place, so their settings couldn't be checked.
    assert result.exit_code == 1 and "RocketLauncher: no Settings in" in result.output


def test_the_list_of_runs_holds_moves_and_fixed_paths_in_order(moved, tmp_path, records):
    _run("--from", tmp_path / "Arcade", "--to", moved.root, "--apply")
    fixed = next(records.glob("*.json"))
    later, earlier = records / "migrate-29990101_000000.json", records / "migrate-20000101_000000.json"
    for record in (later, earlier):
        record.write_text(json.dumps({"timestamp": record.stem[8:], "moves": []}), encoding="utf-8")

    runs = json.loads(_run("--list-manifests", "--json", command="migrate").stdout)

    assert [run["name"] for run in runs] == [earlier.name, fixed.name, later.name]
    assert f"changed paths from {tmp_path / 'Arcade'} to {moved.root}" in runs[1]["run"]
    assert fixed.name in _run("--list-manifests", command="migrate").output
    assert _run("--undo", later.name).exit_code == 1
    assert _run("--undo", fixed, command="migrate").exit_code == 0
    assert load_config().roms_dir == str(tmp_path / "Arcade" / "ROMs")
