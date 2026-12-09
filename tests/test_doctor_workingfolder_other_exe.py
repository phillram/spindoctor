"""`doctor` "PC game programs": a WorkingFolder that holds another copy of the program.

RocketLauncher's PCLauncher starts a game's ``Application`` by its file name
inside ``WorkingFolder`` (``Run, "<file name>", <WorkingFolder>``).  A game
that ships its own copy of the engine (a Doom mod with its own source port, a
fan game with its own emulator) and whose ``WorkingFolder`` is the game's
folder starts that copy, not the program ``Application`` names: other
settings, other keys, other DLLs.  The check used to read that copy's DLLs and
say nothing; now it warns, naming both.  An ``Application`` that is itself in
``WorkingFolder`` stays OK.  The cabinet builders come from
``test_doctor_pc_game_programs``.
"""
from __future__ import annotations

import os

import pytest

from spindoctor import health
from tests.test_doctor_pc_game_programs import _cabinet, _game_ini, _pe, _row, _wheel, _write
from tests.test_doctor_pc_game_programs import windows  # noqa: F401  (the stand-in Windows folder fixture)

OK = health.Status.OK
WARN = health.Status.WARN
INFO = health.Status.INFO

# Every test runs with a stand-in Windows folder (SystemRoot) and an empty PATH.
pytestmark = pytest.mark.usefixtures("windows")

ROW = "Other copy in start folder"
SYSTEM = "PC Games"


def _engine(tmp_path, name="uzdoom.exe", imports=("KERNEL32.dll",)):
    """The wheel's own copy of the engine, outside every game's folder."""
    return _write(tmp_path / "Emulators" / "Engine" / name, _pe(list(imports)))


def test_other_copy_in_working_folder_warns_naming_both(tmp_path):
    cfg, rl, folder = _cabinet(tmp_path, ["Moon Base CE", "Hell Gate"])
    engine = _engine(tmp_path)
    game = folder / "Moon Base CE"
    bundled = _write(game / "uzdoom.exe", _pe(["KERNEL32.dll"]))
    ini = _game_ini(rl, "Moon Base CE", Application=engine, Parameters="-file moonbase.pk3", WorkingFolder=game)
    # A game whose folder holds no copy of its own starts the wheel's engine:
    # that is the "Start folder" FAIL, not this row.
    _game_ini(rl, "Hell Gate", Application=engine, WorkingFolder=engine.parent)

    result = health.check_pc_game_programs(cfg)
    node = _wheel(cfg)
    row = _row(node, ROW)
    assert row is not None and row.status == WARN
    assert node.status == WARN and result.status == WARN
    assert row.detail.startswith("1 game(s) start another copy of their program")
    assert "by its file name inside WorkingFolder" in row.detail
    assert f"Moon Base CE: {bundled} starts, not {engine}" in row.detail
    assert "Hell Gate" not in row.detail
    assert f"WorkingFolder={engine.parent} under [Moon Base CE] in {ini}" in row.fix
    assert "point Application at it" in row.fix and "uzdoom.exe" in row.fix
    assert _row(node, "Start folder") is None
    assert node.detail == "2 game(s) read"


def test_application_in_working_folder_stays_ok(tmp_path):
    cfg, rl, folder = _cabinet(tmp_path, ["Moon Base CE", "Run Gun", "Hell Gate"])
    game = folder / "Moon Base CE"
    exe = _write(game / "uzdoom.exe", _pe(["KERNEL32.dll"]))
    _game_ini(rl, "Moon Base CE", Application=exe, WorkingFolder=game)
    # The same folder spelled another way: a trailing separator, a "..".
    gun = _write(folder / "Run Gun" / "gun.exe", _pe())
    _game_ini(rl, "Run Gun", Application=gun, WorkingFolder=f"{gun.parent}{os.sep}")
    gate = _write(folder / "Hell Gate" / "gate.exe", _pe())
    _game_ini(rl, "Hell Gate", Application=gate, WorkingFolder=folder / "Run Gun" / ".." / "Hell Gate")
    node = _wheel(cfg)
    assert node.status == OK and node.children == []
    assert node.detail == "3 game(s) OK"


def test_relative_working_folder_of_the_programs_own_folder_is_ok(tmp_path):
    cfg, rl, folder = _cabinet(tmp_path, ["Moon Base CE"])
    exe = _write(folder / "Moon Base CE" / "uzdoom.exe", _pe())
    # A relative WorkingFolder starts from the RocketLauncher folder.
    rel = os.path.relpath(exe.parent, rl)
    _game_ini(rl, "Moon Base CE", Application=exe, WorkingFolder=rel)
    assert _wheel(cfg).status == OK


def test_relative_working_folder_with_another_copy_warns(tmp_path):
    cfg, rl, folder = _cabinet(tmp_path, ["Moon Base CE"])
    engine = _engine(tmp_path)
    bundled = _write(folder / "Moon Base CE" / "uzdoom.exe", _pe())
    _game_ini(rl, "Moon Base CE", Application=os.path.relpath(engine, rl),
              WorkingFolder=os.path.relpath(bundled.parent, rl))
    row = _row(_wheel(cfg), ROW)
    assert row is not None and f"Moon Base CE: {bundled} starts, not {engine}" in row.detail


def test_copy_whose_name_differs_only_in_case_warns(tmp_path):
    cfg, rl, folder = _cabinet(tmp_path, ["Moon Base CE"])
    engine = _engine(tmp_path, "uzdoom.exe")
    bundled = _write(folder / "Moon Base CE" / "UZDoom.exe", _pe())
    _game_ini(rl, "Moon Base CE", Application=engine, WorkingFolder=bundled.parent)
    row = _row(_wheel(cfg), ROW)
    assert row is not None and f"Moon Base CE: {bundled} starts, not {engine}" in row.detail
    assert "If the UZDoom.exe in WorkingFolder" in row.fix


def test_the_copy_that_starts_is_the_one_whose_dlls_are_read(tmp_path):
    cfg, rl, folder = _cabinet(tmp_path, ["Street Duo"])
    exe = _write(folder / "Street Duo" / "StreetDuo.exe", _pe(["KERNEL32.dll"]))
    copy = _write(folder / "Street Duo" / "bin" / "streetduo.exe", _pe(["steam_api.dll"]))
    _game_ini(rl, "Street Duo", Application=exe, WorkingFolder=copy.parent)
    node = _wheel(cfg)
    assert f"Street Duo: {copy} starts, not {exe}" in _row(node, ROW).detail
    assert "Street Duo: streetduo.exe needs steam_api.dll" in _row(node, "Missing DLLs").detail


def test_several_games_are_counted_and_the_fix_names_the_first(tmp_path):
    names = [f"Mod {i}" for i in range(1, 8)]
    cfg, rl, folder = _cabinet(tmp_path, names)
    engine = _engine(tmp_path)
    for name in names:
        _write(folder / name / "uzdoom.exe", _pe())
        _game_ini(rl, name, Application=engine, WorkingFolder=folder / name)
    row = _row(_wheel(cfg), ROW)
    assert row.detail.startswith("7 game(s) start another copy")
    assert row.detail.endswith(" and 2 more")
    assert "under [Mod 1] in" in row.fix


def test_fix_names_the_ini_that_sets_working_folder(tmp_path):
    cfg, rl, folder = _cabinet(tmp_path, ["Moon Base CE"])
    engine = _engine(tmp_path)
    game = folder / "Moon Base CE"
    _write(game / "uzdoom.exe", _pe())
    _game_ini(rl, "Moon Base CE", Application=engine)
    # PCLauncher reads each key on its own: WorkingFolder from <System>.ini.
    shared = _write(rl / "Modules" / "PCLauncher" / f"{SYSTEM}.ini", f"[Moon Base CE]\nWorkingFolder={game}\n")
    row = _row(_wheel(cfg), ROW)
    assert f"under [Moon Base CE] in {shared}" in row.fix


def test_only_the_application_starts_in_working_folder(tmp_path):
    cfg, rl, folder = _cabinet(tmp_path, ["Brawl Night"])
    game = folder / "Brawl Night"
    exe = _write(game / "BrawlNight.exe", _pe())
    tool = _write(tmp_path / "Tools" / "trainer.exe", _pe())
    _write(game / "trainer.exe", _pe())  # PreLaunch/PostExit start in their own folder
    _game_ini(rl, "Brawl Night", Application=exe, WorkingFolder=game, PreLaunch=tool, PostExit=tool)
    assert _wheel(cfg).status == OK


@pytest.mark.parametrize("keys", [
    {"SteamID": "207140"},
    {"OriginGame": "true"},
    {"DiscImage": "disc.iso"},
], ids=["steam", "origin", "disc-image"])
def test_games_not_started_from_working_folder_are_left_out(tmp_path, keys):
    cfg, rl, folder = _cabinet(tmp_path, ["Moon Base CE"])
    engine = _engine(tmp_path)
    _write(folder / "Moon Base CE" / "uzdoom.exe", _pe())
    _game_ini(rl, "Moon Base CE", Application=engine, WorkingFolder=folder / "Moon Base CE", **keys)
    assert _row(_wheel(cfg), ROW) is None


def test_hidden_wheel_is_capped_at_info(tmp_path):
    cfg, rl, folder = _cabinet(tmp_path, ["Moon Base CE"], hidden=[SYSTEM])
    engine = _engine(tmp_path)
    _write(folder / "Moon Base CE" / "uzdoom.exe", _pe())
    _game_ini(rl, "Moon Base CE", Application=engine, WorkingFolder=folder / "Moon Base CE")
    node = _wheel(cfg)
    assert node.status == INFO and _row(node, ROW).status == INFO


def _folder_link(link, target):
    """*link* as another name for the folder *target*: a junction on Windows
    (no privilege needed), a symbolic link elsewhere."""
    try:
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
        else:
            os.symlink(target, link, target_is_directory=True)
    except (OSError, AttributeError, ImportError) as exc:  # pragma: no cover - depends on the OS
        pytest.skip(f"can't link a folder here: {exc}")


def test_working_folder_linked_to_the_programs_own_folder_is_ok(tmp_path):
    cfg, rl, folder = _cabinet(tmp_path, ["Moon Base CE"])
    exe = _write(folder / "Moon Base CE" / "uzdoom.exe", _pe())
    link = tmp_path / "Link to Moon Base CE"
    _folder_link(link, exe.parent)
    _game_ini(rl, "Moon Base CE", Application=exe, WorkingFolder=link)
    assert _wheel(cfg).status == OK


def test_same_folder_helper(tmp_path):
    a = tmp_path / "Game"
    a.mkdir()
    (tmp_path / "Other").mkdir()
    assert health._same_folder(a, tmp_path / "Other" / ".." / "Game")
    assert health._same_folder(a, a)
    assert not health._same_folder(a, tmp_path / "Other")
    assert not health._same_folder(a, tmp_path / "Missing")
    if os.name == "nt":
        assert health._same_folder(a, tmp_path / "GAME")
