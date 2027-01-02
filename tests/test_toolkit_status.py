"""Where each cabinet tool is installed: the GUI checklist's Status column.

`toolkit_status.statuses` only reads.  These build small RocketLauncher and
HyperSpin folders and check what it says for each tool, then install and
uninstall through the CLI and check that it follows.
"""
from __future__ import annotations

from pathlib import Path

from click.testing import CliRunner

from spindoctor import config as config_mod
from spindoctor import toolkit_status as ts
from spindoctor import toolkit_helpers as th
from spindoctor.cli import _resolve_tools_output_dir, cli
from spindoctor.config import Config
from tests.test_install_tools_pick import cabinet  # noqa: F401 (the fixture)


def _wheel(tmp_path, entries=(), rom_path=None):
    hs = tmp_path / "hyperspin"
    rl = tmp_path / "rocketlauncher"
    db = hs / "Databases" / "Toolkit"
    db.mkdir(parents=True)
    games = "".join(f'<game name="{e}" index="" image=""><description>{e}</description></game>\n'
                    for e in entries)
    (db / "Toolkit.xml").write_text(f'<?xml version="1.0"?>\n<menu>\n{games}</menu>\n', encoding="utf-8")
    if rom_path is not None:
        settings = rl / "Settings" / "Toolkit"
        settings.mkdir(parents=True)
        (settings / "Emulators.ini").write_text(
            f"[ROMS]\r\nDefault_Emulator=PCLauncher\r\nRom_Path={rom_path}\r\n", encoding="utf-8")
    rl.mkdir(exist_ok=True)
    return Config(hyperspin_dir=str(hs), rocketlauncher_dir=str(rl)), hs, rl


def _bat(folder: Path, name: str, body: str = "spindoctor-fav rebuild --apply") -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.bat").write_text(f"@echo off\r\n{body}\r\n", encoding="utf-8")


def _startup_script(hs: Path, *targets: str) -> None:
    script_dir = hs / "Utilities" / "Startup and Exit"
    script_dir.mkdir(parents=True)
    (hs / "Settings").mkdir(parents=True, exist_ok=True)
    (hs / "Settings" / "Settings.ini").write_text(
        "[Startup Program]\r\nExecutable=HyperSpin Startup Script.exe\r\n"
        f"Working_Directory={script_dir}\\\r\n", encoding="utf-8")
    (script_dir / "HyperSpin Startup Script.exe").write_bytes(b"MZ")
    lines = "".join(f"Program_To_Run_Target_{n}={t}\r\nProgram_To_Run_Working_Dir_{n}=\r\n"
                    for n, t in enumerate(targets, start=1))
    (script_dir / "HyperSpin Startup Script.ini").write_text(
        f"[Startup]\r\n{lines}[Exit]\r\n", encoding="utf-8")


def test_nothing_installed_and_nothing_set_up():
    found = ts.statuses(Config(), "Toolkit")
    assert set(found) == {h.key for h in th.HELPERS}
    assert set(found.values()) == {ts.NOT_INSTALLED}


def test_on_the_wheel_needs_the_entry_and_the_bat(tmp_path):
    cfg, _hs, rl = _wheel(tmp_path, entries=("Restart Button Lights", "Shut Down Cabinet", "exit"))
    folder = rl / "Modules" / "PCLauncher" / "Toolkit"
    _bat(folder, "Restart Button Lights")
    _bat(folder, "Refresh All")                            # no entry: a preview's leftovers
    found = ts.statuses(cfg, "Toolkit")
    assert found["restart-button-lights"] == "on the Toolkit wheel"
    assert found["shut-down-cabinet"] == "on the Toolkit wheel, but its .bat file is missing"
    assert found["refresh-all"] == "files only: not on the Toolkit wheel"
    assert found["refresh-favorites"] == ts.NOT_INSTALLED


def test_the_wheel_folder_is_its_rom_path_as_install_tools_uses(tmp_path):
    # Forward slashes, as tests/test_install_tools.py uses: CI also runs on Linux.
    cfg, _hs, rl = _wheel(tmp_path, entries=("Restart Button Lights",), rom_path="../Utilities/Toolkit")
    folder = ts.wheel_folder("Toolkit", rl)
    assert folder == (tmp_path / "Utilities" / "Toolkit").resolve()
    assert _resolve_tools_output_dir("Toolkit", rl) == folder
    _bat(folder, "Restart Button Lights")
    assert ts.statuses(cfg, "Toolkit")["restart-button-lights"] == "on the Toolkit wheel"


def test_the_tools_menu_folder_and_a_typed_one(tmp_path):
    cfg, _hs, rl = _wheel(tmp_path)
    _bat(rl / "Modules" / "HyperLaunch" / "Tools" / "spindoctor", "Refresh All")
    assert ts.statuses(cfg, "Toolkit")["refresh-all"] == "in the Tools menu folder"
    typed = tmp_path / "Tools"
    _bat(typed, "Set Windows Resolution")
    found = ts.statuses(cfg, "Toolkit", typed)
    assert found["set-windows-resolution"] == "in the Tools menu folder"
    assert found["refresh-all"] == ts.NOT_INSTALLED


def test_no_wheel_picked_shows_only_the_tools_menu(tmp_path):
    cfg, _hs, rl = _wheel(tmp_path, entries=("Refresh All",))
    _bat(rl / "Modules" / "PCLauncher" / "Toolkit", "Refresh All")
    assert ts.statuses(cfg, "")["refresh-all"] == ts.NOT_INSTALLED


def test_startup_tools_follow_the_startup_script(tmp_path):
    cfg, hs, rl = _wheel(tmp_path)
    _startup_script(hs, "HyperSearch.exe", '"Idle Tour.bat"')
    _bat(rl / "Modules" / "HyperLaunch" / "Tools" / "spindoctor", "HyperSpin Watchdog")
    assert ts.statuses(cfg, "Toolkit")["idle-tour"] == "starts with HyperSpin, but its .bat file is missing"
    _bat(hs / "Utilities" / "Startup and Exit", "Idle Tour")
    found = ts.statuses(cfg, "Toolkit")
    assert found["idle-tour"] == "starts with HyperSpin"
    assert found["hyperspin-watchdog"] == "files only: not started with HyperSpin"


def test_another_programs_bat_or_one_whose_exe_is_gone_is_not_an_install(tmp_path):
    cfg, _hs, rl = _wheel(tmp_path, entries=("Restart Button Lights", "Refresh All"))
    folder = rl / "Modules" / "PCLauncher" / "Toolkit"
    exe = tmp_path / "SpinDoctor" / "spindoctor-gui.exe"
    _bat(folder, "Restart Button Lights", "RestartLights.exe")
    _bat(folder, "Restart Cabinet", "shutdown /r")
    _bat(folder, "Refresh All", f'"{exe}" --run-tool spindoctor-fav rebuild --apply')
    found = ts.statuses(cfg, "Toolkit")
    assert found["restart-button-lights"] == f"on the Toolkit wheel, but {ts.ANOTHER}"
    assert found["restart-cabinet"] == f"{ts.NOT_INSTALLED}: {ts.ANOTHER}"
    assert found["refresh-all"] == ("on the Toolkit wheel, but the SpinDoctor program it runs is gone: "
                                    "install it again")
    exe.parent.mkdir()
    exe.touch()
    assert ts.statuses(cfg, "Toolkit")["refresh-all"] == "on the Toolkit wheel"


def test_a_database_that_cant_be_read_is_a_status(tmp_path):
    cfg, hs, _rl = _wheel(tmp_path)
    (hs / "Databases" / "Toolkit" / "Toolkit.xml").write_text("<menu><game", encoding="utf-8")
    found = ts.statuses(cfg, "Toolkit")
    assert found["refresh-all"].startswith("couldn't read the Toolkit wheel")
    assert found["idle-tour"] == ts.NOT_INSTALLED


def test_install_and_uninstall_through_the_cli(cabinet):  # noqa: F811 (the fixture)
    def status():
        return ts.statuses(config_mod.load_config(), "Toolkit")["restart-button-lights"]

    def run(*args):
        return CliRunner().invoke(cli, list(args), catch_exceptions=False)

    assert status() == ts.NOT_INSTALLED
    assert run("install-tools", "--tool", "restart-button-lights", "--add-to-system", "Toolkit").exit_code == 0
    assert status() == ts.NOT_INSTALLED                    # a preview writes nothing
    assert run("install-tools", "--tool", "restart-button-lights", "--add-to-system", "Toolkit",
               "--apply").exit_code == 0
    assert status() == "on the Toolkit wheel"
    assert run("uninstall-tools", "--tool", "restart-button-lights", "--add-to-system", "Toolkit",
               "--apply").exit_code == 0
    assert status() == ts.NOT_INSTALLED
