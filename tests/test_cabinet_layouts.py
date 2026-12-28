"""Cabinet-shaped, invented fixtures, with no dependency on a private snapshot."""
from __future__ import annotations

import inspect
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from click.testing import CliRunner

from spindoctor import ledblinky, rocketlauncher
from spindoctor.audit import audit_system
from spindoctor.cli import cli
from spindoctor.config import load_config
from tests.harness.cabinet import build_cabinet, write_config
from tests.harness.cli_runner import Sandbox


def _bytes(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.fixture
def config_home(tmp_path, config_home_factory):
    # Child processes discover HOME/.spindoctor, not the unit-test default's
    # arbitrary config-directory name.
    return config_home_factory(tmp_path / "home" / ".spindoctor")


@pytest.fixture
def integrated(tmp_path, config_home):
    cab = build_cabinet(tmp_path / "Example Cabinet", integrated=True)
    write_config(cab)
    return cab


@pytest.mark.parametrize("integrated", [False, True])
def test_cli_finds_systems_in_both_hyperspin_layouts(tmp_path, config_home, integrated):
    cab = build_cabinet(tmp_path / "Example Cabinet", integrated=integrated)
    write_config(cab)
    before = _bytes(cab.root)
    runner = CliRunner()
    result = runner.invoke(cli, ["systems", "--json"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert set(cab.systems) <= set(json.loads(result.output))
    result = runner.invoke(cli, ["systems", "--pc-only", "--json"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == ["PC Games"]
    assert _bytes(cab.root) == before


def test_nested_tools_and_mixed_pc_layouts(integrated):
    cab = integrated
    assert cab.hyperspin == cab.root
    assert cab.rocketlauncher.parent == cab.hyperspin
    assert cab.ledblinky.parent == cab.hyperspin
    settings = cab.rocketlauncher / "Settings"
    assert (settings / "PC Games.ini").is_file()
    assert (settings / "PC Games" / "Emulators.ini").is_file()
    assert rocketlauncher._read_system_default_emulator("PC Games", cab.rocketlauncher) == "PCLauncher"
    assert rocketlauncher.read_rl_rom_extensions("PC Games", cab.rocketlauncher) == {"ini"}


@pytest.mark.parametrize("system,expected", [
    ("MAME", 3), ("Arcade Classics", 1), ("Nintendo Entertainment System", 3),
])
def test_relative_shared_and_versioned_emulator_routing(integrated, system, expected):
    result = audit_system(
        system, load_config(), check_media_flag=False, check_mame_controls=False, fuzzy=False,
    )
    assert result.roms_in_db == expected
    assert result.db_entries_no_rom == 0
    assert result.roms_not_in_db == 0
    assert all(integrated.root in entry.rom_path.parents for entry in result.entries if entry.rom_path)
    if system == "Arcade Classics":
        assert [e.rom_name for e in result.entries] == ["pacman"]
        assert "MAME" in result.shared_rom_folders[str(integrated.roms / "MAME")]


def test_versioned_alias_can_change_without_changing_fixture_code(integrated):
    settings = integrated.rocketlauncher / "Settings"
    for path in (settings / "Global Emulators.ini",
                 settings / "Nintendo Entertainment System" / "Emulators.ini"):
        text = path.read_text(encoding="utf-8")
        path.write_text(text.replace("Console Emulator 9.9", "Console Emulator 10.0"), encoding="utf-8")
    result = audit_system(
        "Nintendo Entertainment System", load_config(),
        check_media_flag=False, check_mame_controls=False, fuzzy=False,
    )
    assert result.roms_in_db == 3
    assert result.db_entries_no_rom == 0


def test_lighting_profile_has_two_rgb_controllers_and_real_control_sections(integrated):
    root = ET.parse(integrated.ledblinky / "LEDBlinkyInputMap.xml").getroot()
    controllers = root.findall("ledController")
    assert len(controllers) == 2
    assert [len(c.findall("port")) for c in controllers] == [6, 6]
    assert {p.get("type") for p in root.iter("port")} == set("RGB")
    assert ledblinky._input_map_codes(load_config()) == {
        "KEYCODE_ESC", "KEYCODE_ENTER", "KEYCODE_A", "KEYCODE_B",
    }
    for name in ("Controls.ini", "Colors.ini"):
        assert {"pacman", "galaga"} <= set(ledblinky.parse_ini_sections(integrated.ledblinky / name))


@pytest.mark.parametrize("apply", [False, True])
def test_cli_scoped_lighting_edit_preserves_other_wheels_and_global_definitions(integrated, apply):
    cab = integrated
    xml = cab.ledblinky / "LEDBlinkyControls.xml"
    before = _bytes(cab.root)
    old_tree = ET.parse(xml)
    result = CliRunner().invoke(cli, [
        "ledblinky", "admin-leds", "set", "--exit", "Blue", "--emulator", "MAME", "--no-backup",
    ] + (["--apply"] if apply else []), catch_exceptions=False)
    assert result.exit_code == 0, result.output
    after = _bytes(cab.root)
    if not apply:
        assert after == before
        return
    assert {p for p in after if before.get(p) != after[p]} == {xml.relative_to(cab.root)}
    new_tree = ET.parse(xml)
    for section in ('emulator[@emuname="Nintendo_Entertainment_System"]', "controlDefaults"):
        assert ET.tostring(new_tree.find(section)) == ET.tostring(old_tree.find(section))
    control = new_tree.find('emulator[@emuname="MAME"]/controlGroup/player/control[@name="UI_CANCEL"]')
    assert control.get("color") == "Blue"


@pytest.mark.parametrize("integrated", [False, True])
def test_sandbox_relocates_absolute_ini_and_pc_paths_and_keeps_template_unchanged(
    tmp_path, config_home, integrated,
):
    cab = build_cabinet(tmp_path / "Example Cabinet", integrated=integrated)
    write_config(cab)
    # Exercise native and forward-slash paths, as both occur in cabinet INIs.
    marker = cab.rocketlauncher / "Settings" / "Path sample.ini"
    marker.write_text(f"[Paths]\nNative={cab.root}\nForward={cab.root.as_posix()}\n", encoding="utf-8")
    json_marker = cab.root / "Path sample.json"
    json_marker.write_text(json.dumps({"path": str(cab.root / "PC")}), encoding="utf-8")
    before = _bytes(cab.root)
    box = Sandbox(cab.root, config_home.parent)
    try:
        work, home = box._fresh()
        copied_root = work / cab.root.name
        for path in copied_root.rglob("*.ini"):
            text = path.read_text(encoding="utf-8")
            assert str(cab.root) not in text
            assert cab.root.as_posix() not in text
        cfg = json.loads((home / config_home.name / "config.json").read_text(encoding="utf-8"))
        assert cfg["hyperspin_dir"] == str(copied_root if integrated else copied_root / "HyperSpin")
        data = json.loads((copied_root / json_marker.name).read_text(encoding="utf-8"))
        assert data["path"] == str(copied_root / "PC")
        ini = copied_root / "RocketLauncher" / "Modules" / "PCLauncher" / "PC Games" / "Space Garden.ini"
        assert str(copied_root / "PC" / "Space Garden") in ini.read_text(encoding="utf-8")
        ini.write_text("[Settings]\nApplication=changed\n", encoding="utf-8")
        assert _bytes(cab.root) == before
    finally:
        box.cleanup()


def test_fixture_is_generated_without_external_paths_or_identity_metadata(integrated, config_home):
    cfg = json.loads((config_home / "config.json").read_text(encoding="utf-8"))
    for key, value in cfg.items():
        if any(word in key.lower() for word in ("password", "token", "username", "devid", "api_key")):
            assert not value, key
    text_files = [p for p in integrated.root.rglob("*") if p.suffix.lower() in (".xml", ".ini", ".json")]
    for path in text_files:
        text = path.read_text(encoding="utf-8")
        # pytest's temporary directory may itself be under a user's profile.
        # It is generated at runtime, not imported cabinet identity data.
        text = text.replace(str(integrated.root), "<CAB>").replace(integrated.root.as_posix(), "<CAB>")
        assert not re.search(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", text)
        assert not re.search(r"https?://", text)
        assert not re.search(r"(?i)[A-Z]:[\\/]Users[\\/]", text)
        assert not re.search(r"(?i)[A-Z]:[\\/]", text)
    # Public fixtures must remain usable without a mounted private cabinet.
    from tests.harness import cabinet
    source = inspect.getsource(cabinet)
    assert not re.search(r"(?i)[A-Z]:[\\/]", source)


@pytest.mark.parametrize("args", [
    ["systems", "--pc-only", "--json"],
    ["mainmenu", "show"],
    ["ledblinky", "colors", "list"],
    ["ledblinky", "admin-leds", "show"],
    ["ledblinky", "admin-leds", "set", "--exit", "Blue", "--emulator", "MAME", "--apply", "--no-backup"],
])
def test_integrated_profile_cli_runs_in_private_subprocess_copy(integrated, config_home, args):
    before = _bytes(integrated.root)
    box = Sandbox(integrated.root, config_home.parent)
    try:
        result = box.run("spindoctor", args, timeout=30)
        assert not result.crashed, result.output
        assert result.exit_code == 0, result.output
        assert _bytes(integrated.root) == before
        if args[-1] == "--json":
            assert json.loads(result.output) == ["PC Games"]
        if "--apply" in args:
            copied_xml = result.workdir / integrated.root.name / "LEDBlinky" / "LEDBlinkyControls.xml"
            tree = ET.parse(copied_xml)
            control = tree.find('emulator[@emuname="MAME"]/controlGroup/player/control[@name="UI_CANCEL"]')
            assert control.get("color") == "Blue"
    finally:
        box.cleanup()


def test_sandbox_points_every_user_and_machine_folder_into_its_home(tmp_path, config_home, monkeypatch):
    """A command must not read or write the developer's AppData, temp folder or
    Program Files: boot-intros once read an emulator's settings from there."""
    import subprocess

    from tests.harness import cli_runner

    cab = build_cabinet(tmp_path / "Example Cabinet")
    write_config(cab)
    seen = {}

    def fake_run(argv, cwd, env, **kwargs):
        seen.update(env)
        return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(cli_runner.subprocess, "run", fake_run)
    box = Sandbox(cab.root, config_home.parent)
    try:
        run = box.run("spindoctor", ["--version"])
    finally:
        box.cleanup()
    home = Path(seen["USERPROFILE"])
    # Path.is_relative_to is 3.9+; the suite also runs on 3.8.
    assert Path(box.base) in home.parents
    for name in ("APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA"):
        assert home in Path(seen[name]).parents, name
    assert run.exit_code == 0
