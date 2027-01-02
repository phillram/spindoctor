"""DemulShooter's own target lists decide what ``lightgun configure`` writes.

DemulShooter.exe and DemulShooterX64.exe each accept a fixed ``-target``
list and exit on any other value ("Unsupported [target] parameter").  MAME
and Supermodel read light guns themselves and have no target, the Dolphin
target is ``dolphin5``, Flycast is a DemulShooterX64.exe target, and no
target runs Dreamcast games.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pytest
from click import unstyle
from click.testing import CliRunner

from spindoctor import health
from spindoctor.backup import find_sidecars
from spindoctor.cli import cli
from spindoctor.config import Config, load_config, save_config
from spindoctor.lightgun import (
    LightgunInstall,
    NoDemulShooterTarget,
    demulshooter_default_targets,
    guess_demulshooter_target,
    no_demulshooter_reason,
    plan_wire_system,
)

# The -target values DemulShooter's command-line parsers accept
# (DemulShooter/Program.cs and DemulShooterX64/Program.cs, _SystemTargets).
DEMULSHOOTER_TARGETS = {
    "arcadepc", "chihiro", "coastal", "demul057", "demul058", "demul07a",
    "dolphin5", "es4", "gamewax", "globalvr", "konami", "lindbergh", "model2",
    "ppmarket", "rawthrill", "ringedge2", "ringwide", "ttx", "windows",
}
DEMULSHOOTERX64_TARGETS = {
    "alls", "arcadepc", "es3", "flycast", "rpcs3", "rawthrill", "seganu", "windows",
}


@pytest.fixture(autouse=True)
def _no_system_scan_roots(monkeypatch):
    """configure also scans Program Files, LocalAppData and the Start Menu;
    keep a lightgun install on the test machine out of these tests."""
    for var in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA",
                "APPDATA", "PROGRAMDATA"):
        monkeypatch.delenv(var, raising=False)


def _write(p: Path, body: str = "x") -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")
    return p


def _cabinet(tmp_path, system, body="[Settings]\nDefault_Emulator=Emu\n"):
    rl = tmp_path / "rl"
    ini = _write(rl / "Settings" / f"{system}.ini", body)
    cfg = Config(roms_dir=str(tmp_path / "roms"), hyperspin_dir=str(tmp_path / "hs"),
                 rocketlauncher_dir=str(rl))
    return cfg, ini


def _install(tmp_path, *names):
    folder = tmp_path / "tools" / "DemulShooter"
    for name in names or ("DemulShooter.exe",):
        _write(folder / name)
    return LightgunInstall(demulshooter_exe=folder / (names or ("DemulShooter.exe",))[0])


def _node(check, name):
    return next(c for c in check.children if c.name == name)


# ─── the map ────────────────────────────────────────────────────────────────

def test_every_default_target_is_one_demulshooter_accepts():
    targets = demulshooter_default_targets()
    assert targets
    assert set(targets) <= DEMULSHOOTER_TARGETS | DEMULSHOOTERX64_TARGETS


@pytest.mark.parametrize("system, expected", [
    ("Sega Triforce", "dolphin5"),
    ("Sega RingEdge 2", "ringedge2"),
    ("Flycast", "flycast"),
    ("Sega Naomi", "demul07a"),
    ("Sega Model 2", "model2"),
    ("MAME", None),
    ("Gun Games (MAME)", None),
    ("Sega Model 3", None),
    ("Sega Dreamcast", None),
])
def test_default_targets(system, expected):
    assert guess_demulshooter_target(system) == expected


@pytest.mark.parametrize("system, says", [
    ("MAME", "MAME reads light guns itself"),
    ("Sega Model 3", "Supermodel reads light guns itself"),
    ("Sega Dreamcast", "Light Gun"),
])
def test_systems_without_a_target_say_how_their_emulator_reads_guns(system, says):
    assert says in no_demulshooter_reason(system)


@pytest.mark.parametrize("system", ["Sega Naomi", "Nintendo Entertainment System"])
def test_other_systems_have_no_reason(system):
    assert no_demulshooter_reason(system) is None


# ─── configure ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("system", ["MAME", "Sega Model 3", "Sega Dreamcast"])
def test_configure_writes_no_hook_for_a_system_demulshooter_has_no_target_for(
        tmp_path, system):
    cfg, _ini = _cabinet(tmp_path, system)
    with pytest.raises(NoDemulShooterTarget, match="DemulShooter has no target for"):
        plan_wire_system(system, cfg, _install(tmp_path))
    # Said even before DemulShooter is installed: it isn't needed.
    with pytest.raises(NoDemulShooterTarget):
        plan_wire_system(system, cfg, LightgunInstall())


def test_target_override_still_wires_such_a_system(tmp_path):
    cfg, _ini = _cabinet(tmp_path, "MAME")
    plan = plan_wire_system("MAME", cfg, _install(tmp_path), target_override="windows")
    assert "-target=windows" in plan.pre_launch_command


def test_triforce_gets_dolphin5(tmp_path):
    cfg, _ini = _cabinet(tmp_path, "Sega Triforce")
    plan = plan_wire_system("Sega Triforce", cfg, _install(tmp_path))
    assert "-target=dolphin5" in plan.pre_launch_command


def test_flycast_runs_demulshooterx64_from_the_same_folder(tmp_path):
    cfg, _ini = _cabinet(tmp_path, "Flycast")
    install = _install(tmp_path, "DemulShooter.exe", "DemulShooterX64.exe")
    plan = plan_wire_system("Flycast", cfg, install)
    assert plan.pre_launch_command.startswith(
        f'"{install.demulshooter_exe.with_name("DemulShooterX64.exe")}" -target=flycast')
    assert plan.post_launch_command == 'taskkill /IM "DemulShooterX64.exe" /F'


def test_flycast_without_demulshooterx64_is_refused(tmp_path):
    cfg, _ini = _cabinet(tmp_path, "Flycast")
    with pytest.raises(ValueError, match="DemulShooterX64.exe"):
        plan_wire_system("Flycast", cfg, _install(tmp_path))


def test_a_demulshooter_exe_target_keeps_demulshooter_exe(tmp_path):
    cfg, _ini = _cabinet(tmp_path, "Sega Model 2")
    install = _install(tmp_path, "DemulShooter.exe", "DemulShooterX64.exe")
    plan = plan_wire_system("Sega Model 2", cfg, install)
    assert plan.pre_launch_command.startswith(f'"{install.demulshooter_exe}" -target=model2')
    assert plan.post_launch_command == 'taskkill /IM "DemulShooter.exe" /F'


@pytest.mark.parametrize("apply_flag", [[], ["--apply"]])
def test_configure_cli_explains_and_changes_nothing(tmp_path, config_home, apply_flag):
    cfg, ini = _cabinet(tmp_path, "MAME")
    _write(Path(cfg.rocketlauncher_dir) / "Modules" / "DemulShooter" / "DemulShooter.exe")
    save_config(cfg)
    before = ini.read_text(encoding="utf-8")
    result = CliRunner().invoke(cli, ["lightgun", "configure", "--system", "MAME", *apply_flag])
    assert result.exit_code == 0, result.output
    out = " ".join(unstyle(result.output).split())
    assert "DemulShooter has no target for 'MAME'" in out
    assert "MAME reads light guns itself" in out
    assert "Nothing to wire" in out
    assert ini.read_text(encoding="utf-8") == before
    assert "MAME" not in load_config().lightgun_systems()


@pytest.mark.parametrize("hook, when", [("Pre_Launch_App", "before"), ("Post_Launch_App", "after")])
def test_configure_says_and_backs_up_what_it_replaces(tmp_path, config_home, hook, when):
    """Another program's command was replaced with no word of it and no copy."""
    other = r"C:\Tools\[CRT]\SetRes.exe 640 480"
    body = f"[Settings]\nDefault_Emulator=Emu\n{hook}={other}\n[Emu]\n{hook}=keep me\n"
    cfg, ini = _cabinet(tmp_path, "Sega Model 2", body)
    _write(Path(cfg.rocketlauncher_dir) / "Modules" / "DemulShooter" / "DemulShooter.exe")
    save_config(cfg)

    def configure(*flags):
        result = CliRunner().invoke(cli, ["lightgun", "configure", "--system", "Sega Model 2", *flags])
        assert result.exit_code == 0, result.output
        return " ".join(unstyle(result.output).split())

    preview = configure()
    assert f"Existing {hook} will be replaced (was: {other})" in preview
    assert f"RocketLauncher will no longer run that program {when} Sega Model 2's games" in preview
    assert "backed up first" in preview
    assert [p.name for p in ini.parent.iterdir()] == [ini.name]
    assert ini.read_text(encoding="utf-8") == body

    applied = configure("--apply")
    after = ini.read_text(encoding="utf-8")
    assert other not in after and "-target=model2" in after
    assert after.endswith(f"[Emu]\n{hook}=keep me\n")
    backup, = find_sidecars(ini)
    assert backup.read_text(encoding="utf-8") == body
    assert "Backup:" in applied

    # Nothing of anyone's is left to replace.
    assert "replaced" not in configure("--apply")
    assert find_sidecars(ini) == [backup]


def test_the_gui_asks_before_it_replaces_another_programs_command(tmp_path, config_home, monkeypatch):
    """Configure system wrote over it at one click, and said so only afterward."""
    from tests.test_gui import _genmedia_logic_app, _Value

    before, after = r"C:\Tools\JoyToKey.exe (menu)", r"C:\Tools\SetRes.exe 640 480"
    cfg, ini = _cabinet(tmp_path, "Sega Model 2",
                        f"[Settings]\nDefault_Emulator=Emu\nPre_Launch_App={before}\nPost_Launch_App={after}\n")
    _write(Path(cfg.rocketlauncher_dir) / "Modules" / "DemulShooter" / "DemulShooter.exe")
    save_config(cfg)
    app = _genmedia_logic_app(monkeypatch, apply=True)
    app._lg_system_var, app._lg_target_var, app._lg_extra_args_var = _Value("Sega Model 2"), _Value(), _Value()
    app._global_verbose_var = _Value(False)
    app._cli_preview = lambda args: CliRunner().invoke(cli, args, env={"COLUMNS": "1000"}).stdout
    app.messagebox.askyesno.return_value = False
    app._run_lg_configure()
    asked = app.messagebox.askyesno.call_args.args[1]
    assert f"Before a game: {before}\nAfter a game: {after}\n" in asked and "backed up first" in asked
    app._run_cli.assert_not_called()
    app.messagebox.askyesno.return_value = True
    app._run_lg_configure()
    configure = ["lightgun", "configure", "--system", "Sega Model 2"]
    app._run_cli.assert_called_once_with("spindoctor", configure + ["--apply"])

    app.messagebox.askyesno.reset_mock()
    app._global_apply_var.set(False)
    app._run_lg_configure()         # a preview only says it
    app._run_cli.assert_called_with("spindoctor", configure)
    app._global_apply_var.set(True)
    ini.write_text("[Settings]\nDefault_Emulator=Emu\n", encoding="utf-8")
    app._run_lg_configure()         # nothing there to replace
    app._run_cli.assert_called_with("spindoctor", configure + ["--apply"])
    app.messagebox.askyesno.assert_not_called()

    # Not looked up: nothing is written unasked.
    app._run_background = lambda _work, _done, failed: failed(OSError("no answer"))
    app._report_action_error = Mock()
    calls = app._run_cli.call_count
    app._run_lg_configure()
    assert app._run_cli.call_count == calls and app._report_action_error.called


def test_configure_backs_up_also_when_it_only_adds_lines(tmp_path, config_home):
    """Only replacing a command made a backup, so there was no way back."""
    body = "[Settings]\nDefault_Emulator=Emu\n"
    cfg, ini = _cabinet(tmp_path, "Sega Model 2", body)
    _write(Path(cfg.rocketlauncher_dir) / "Modules" / "DemulShooter" / "DemulShooter.exe")
    save_config(cfg)

    def configure(*flags):
        result = CliRunner().invoke(cli, ["lightgun", "configure", "--system", "Sega Model 2", *flags])
        assert result.exit_code == 0, result.output
        return " ".join(unstyle(result.output).split())

    assert "backed up first" in configure()
    configure("--apply")
    backup, = find_sidecars(ini)
    assert backup.read_text(encoding="utf-8") == body
    # A second run changes nothing, so it needs no copy.
    assert "backed up first" not in configure()
    assert "already in" in configure("--apply")
    assert find_sidecars(ini) == [backup]


# ─── doctor ─────────────────────────────────────────────────────────────────

def test_doctor_does_not_send_a_mame_system_to_configure(tmp_path):
    cfg, _ini = _cabinet(tmp_path, "MAME")
    cfg.set_lightgun("MAME", True)
    node = _node(health.check_lightguns(cfg), "MAME")
    assert node.status == health.Status.INFO
    assert "MAME reads light guns itself" in node.detail
    assert not node.fix


@pytest.mark.parametrize("target, status, fix", [
    ("mame", health.Status.WARN, "Remove the DemulShooter Pre_Launch_App"),
    ("supermodel", health.Status.WARN, "Remove the DemulShooter Pre_Launch_App"),
    ("dolphin", health.Status.WARN, "--target dolphin5 --apply"),
    ("dolphin5", health.Status.OK, None),
])
def test_doctor_flags_targets_older_releases_wrote_that_demulshooter_rejects(
        tmp_path, target, status, fix):
    cfg, _ini = _cabinet(tmp_path, "Gun Games", (
        "[Settings]\n"
        f'Pre_Launch_App="C:\\T\\DemulShooter.exe" -target={target} -noresize\n'
        'Post_Launch_App=taskkill /IM "DemulShooter.exe" /F\n'
    ))
    cfg.set_lightgun("Gun Games", True)
    node = _node(_node(health.check_lightguns(cfg), "Gun Games"), "target")
    assert node.status == status
    if fix:
        assert "isn't a DemulShooter target" in node.detail
        assert fix in node.fix
