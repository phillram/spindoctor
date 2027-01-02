"""Sinden / DemulShooter wiring for lightgun systems."""
from __future__ import annotations
from spindoctor import lightgun

import os
from pathlib import Path

import pytest
from click import unstyle
from click.testing import CliRunner

from spindoctor.cli import cli
from spindoctor.config import Config, load_config, save_config
from spindoctor.lightgun import (
    DEFAULT_DEMULSHOOTER_ARGS,
    LightgunInstall,
    _upsert_ini_key,
    apply_wire_plan,
    audit_system_wiring,
    detect_lightgun_install,
    detect_lightgun_wiring,
    guess_demulshooter_target,
    plan_wire_system,
)


@pytest.fixture(autouse=True)
def _no_system_scan_roots(monkeypatch):
    """Detection also scans Program Files, LocalAppData and the Start Menu;
    keep a lightgun install on the test machine out of these tests."""
    for var in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA",
                "APPDATA", "PROGRAMDATA"):
        monkeypatch.delenv(var, raising=False)


def _touch(p: Path, body: str = "x") -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")


# ─── target mapping ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("system, expected", [
    ("MAME", None),  # MAME and Supermodel read guns themselves
    ("Sega Naomi", "demul07a"),
    ("Sega Atomiswave", "demul07a"),
    ("Sega Model 2", "model2"),
    ("Sega Model 3", None),
    ("Flycast", "flycast"),
])
def test_guess_demulshooter_target_known(system, expected):
    assert guess_demulshooter_target(system) == expected


def test_guess_demulshooter_target_unknown_returns_none():
    assert guess_demulshooter_target("Nintendo Entertainment System") is None


# ─── install detection ───────────────────────────────────────────────────────

def test_detect_lightgun_install_finds_demulshooter(tmp_path):
    cfg = Config(
        roms_dir=str(tmp_path),
        hyperspin_dir=str(tmp_path / "hs"),
        rocketlauncher_dir=str(tmp_path / "rl"),
    )
    (tmp_path / "rl" / "Modules" / "DemulShooter").mkdir(parents=True)
    _touch(tmp_path / "rl" / "Modules" / "DemulShooter" / "DemulShooter.exe")

    install = detect_lightgun_install(cfg)
    assert install.has_demulshooter
    assert install.demulshooter_exe.name == "DemulShooter.exe"


def test_detect_lightgun_install_finds_sinden(tmp_path):
    cfg = Config(
        roms_dir=str(tmp_path),
        hyperspin_dir=str(tmp_path / "hs"),
        rocketlauncher_dir=str(tmp_path / "rl"),
    )
    sinden = tmp_path / "hs" / "Tools" / "SindenLightgun"
    _touch(sinden / "Lightgun.exe")
    _touch(sinden / "Lightgun.exe.config")
    install = detect_lightgun_install(cfg)
    assert install.has_sinden
    assert install.sinden_software_dir == sinden


def test_detect_lightgun_install_ignores_folders_merely_named_sinden(tmp_path):
    """A wheel called "Gun Games (Sinden)" puts "sinden" in database and
    media paths; that isn't the Sinden software."""
    cfg = Config(
        roms_dir=str(tmp_path),
        hyperspin_dir=str(tmp_path / "hs"),
        rocketlauncher_dir=str(tmp_path / "rl"),
    )
    (tmp_path / "hs" / "Databases" / "Gun Games (Sinden)").mkdir(parents=True)
    (tmp_path / "hs" / "Media" / "Gun Games (Sinden)" / "Images").mkdir(parents=True)
    install = detect_lightgun_install(cfg)
    assert not install.has_sinden


def _two_demulshooters(tmp_path):
    exes = []
    for build in ("DemulShooter", "DemulShooter Scripts"):
        exe = tmp_path / "rl" / "Modules" / build / "DemulShooter.exe"
        _touch(exe)
        exes.append(exe)
    cfg = Config(
        roms_dir=str(tmp_path),
        hyperspin_dir=str(tmp_path / "hs"),
        rocketlauncher_dir=str(tmp_path / "rl"),
    )
    return cfg, exes


def test_detect_lightgun_install_lists_every_demulshooter(tmp_path):
    cfg, exes = _two_demulshooters(tmp_path)
    install = detect_lightgun_install(cfg)
    assert sorted(install.demulshooter_candidates) == sorted(exes)
    assert install.demulshooter_exe in exes
    assert not install.demulshooter_from_config


def test_both_programs_of_one_release_are_one_install(tmp_path, config_home):
    """Detect asked which one to use."""
    cfg, (exe, other) = _two_demulshooters(tmp_path)
    other.unlink()
    _touch(exe.with_name("DemulShooterX64.exe"))
    install = detect_lightgun_install(cfg)
    assert install.demulshooter_candidates == [install.demulshooter_exe] == [exe]
    save_config(cfg)
    assert "Pick the one" not in CliRunner().invoke(cli, ["lightgun", "detect"]).output


@pytest.mark.parametrize("value", ["..\\Guns\\DemulShooter.exe", "..\\Guns"])
def test_detect_uses_the_path_in_rocketlaunchers_settings(tmp_path, config_home, value):
    cfg, exes = _two_demulshooters(tmp_path)
    own = tmp_path / "Guns" / "DemulShooter.exe"
    _touch(own)
    _touch(tmp_path / "rl" / "Settings" / "RocketLauncher.ini", f"[DemulShooter]\nDemulShooter_Path={value}\n")
    assert detect_lightgun_install(cfg).demulshooter_exe == own
    save_config(cfg)
    shown = " ".join(unstyle(CliRunner().invoke(cli, ["lightgun", "detect"]).output).split())
    assert "(from RocketLauncher's settings)" in shown and "Pick the one" not in shown
    cfg.demulshooter_path = str(exes[1])
    assert detect_lightgun_install(cfg).demulshooter_exe == exes[1]


def test_detect_and_configure_say_how_to_point_at_demulshooter(tmp_path, config_home):
    """Configure said to install it, although it was there in another folder."""
    save_config(Config(roms_dir=str(tmp_path), hyperspin_dir=str(tmp_path / "hs"),
                       rocketlauncher_dir=str(tmp_path / "rl")))
    for args in (["detect"], ["configure", "--system", "Sega Naomi"]):
        shown = unstyle(CliRunner().invoke(cli, ["lightgun", *args]).output)
        assert "spindoctor config set demulshooter_path" in " ".join(shown.split())


def test_a_wheel_named_arcade_guns_is_not_the_program(tmp_path):
    cfg = Config(roms_dir=str(tmp_path), hyperspin_dir=str(tmp_path / "hs"))
    _touch(tmp_path / "hs" / "Databases" / "Arcade Guns" / "Arcade Guns.xml")
    assert detect_lightgun_install(cfg).arcade_guns_dir is None
    program = tmp_path / "hs" / "Tools" / "Arcade Guns"
    _touch(program / "ArcadeGuns.exe")
    assert detect_lightgun_install(cfg).arcade_guns_dir == program


def test_detect_lightgun_install_applies_demulshooter_path(tmp_path):
    """detect, audit and configure all go through detect_lightgun_install,
    so the configured exe must win there, not only in configure."""
    cfg, exes = _two_demulshooters(tmp_path)
    for chosen in exes:
        cfg.demulshooter_path = str(chosen)
        install = detect_lightgun_install(cfg)
        assert install.demulshooter_exe == chosen
        assert install.demulshooter_from_config


def test_bounded_walk_does_not_descend_past_max_depth(tmp_path, monkeypatch):
    """Filtering what's yielded isn't enough: os.walk itself must stop, or a
    scan of Program Files visits every folder in it."""
    import os

    from spindoctor.lightgun import _bounded_walk

    (tmp_path / "a" / "b" / "c" / "d").mkdir(parents=True)
    walked: list[str] = []
    real_scandir = os.scandir

    # Record the directories os.walk lists, not what it yields: before 3.12
    # os.walk recurses through the module-level name, so wrapping os.walk
    # itself re-enters the wrapper and records nested folders twice.
    def recording_scandir(path="."):
        walked.append(Path(path).relative_to(tmp_path).as_posix())
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", recording_scandir)
    yielded = {p.relative_to(tmp_path).as_posix() for _d, p in _bounded_walk(tmp_path, max_depth=2)}
    assert yielded == {".", "a", "a/b"}
    assert sorted(walked) == [".", "a", "a/b"]


def test_detect_lightgun_install_ignores_missing_demulshooter_path(tmp_path):
    cfg, exes = _two_demulshooters(tmp_path)
    cfg.demulshooter_path = str(tmp_path / "gone" / "DemulShooter.exe")
    install = detect_lightgun_install(cfg)
    assert install.demulshooter_exe in exes
    assert not install.demulshooter_from_config


def test_detect_lightgun_install_stats_only_candidate_names(tmp_path, monkeypatch):
    """The scan roots include hyperspin_dir itself, so statting every walked
    entry hits the whole media library on a cabinet; only the four install
    marker names may be checked."""
    cfg = Config(
        roms_dir=str(tmp_path),
        hyperspin_dir=str(tmp_path / "hs"),
        rocketlauncher_dir=str(tmp_path / "rl"),
    )
    wheel = tmp_path / "hs" / "Media" / "MAME" / "Images" / "Wheel"
    for i in range(50):
        _touch(wheel / f"game-{i}.png")
    _touch(tmp_path / "rl" / "Modules" / "DemulShooter" / "DemulShooter.exe")

    stat_count = 0
    real_is_file = Path.is_file

    def counting_is_file(self):
        nonlocal stat_count
        stat_count += 1
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", counting_is_file)
    install = detect_lightgun_install(cfg)
    assert install.has_demulshooter
    assert stat_count == 1


def test_detect_lightgun_install_skips_roots_nested_in_other_roots(tmp_path, monkeypatch):
    """default_scan_roots lists hyperspin_dir\\Tools *and* hyperspin_dir;
    the nested root must not be walked a second time."""
    cfg = Config(
        roms_dir=str(tmp_path),
        hyperspin_dir=str(tmp_path / "hs"),
        rocketlauncher_dir=str(tmp_path / "rl"),
    )
    tools_dir = tmp_path / "hs" / "Tools"
    tools_dir.mkdir(parents=True)

    walked_roots: list[Path] = []
    real_bounded_walk = lightgun._bounded_walk

    def recording_bounded_walk(root, **kwargs):
        walked_roots.append(Path(root))
        return real_bounded_walk(root, **kwargs)

    monkeypatch.setattr(lightgun, "_bounded_walk", recording_bounded_walk)
    detect_lightgun_install(cfg)
    assert tools_dir not in walked_roots
    assert tmp_path / "hs" in walked_roots


# ─── INI scan / per-system audit ─────────────────────────────────────────────

def _wire_ini(rl_dir: Path, system: str, body: str) -> Path:
    settings = rl_dir / "Settings"
    settings.mkdir(parents=True, exist_ok=True)
    p = settings / f"{system}.ini"
    p.write_text(body, encoding="utf-8")
    return p


def test_audit_system_wiring_parses_existing_hooks(tmp_path):
    rl = tmp_path / "rl"
    body = (
        "[Settings]\n"
        "Default_Emulator=MAME\n"
        'Pre_Launch_App="C:\\Tools\\DemulShooter.exe" -target mame -noresize\n'
        'Post_Launch_App=taskkill /IM "DemulShooter.exe" /F\n'
    )
    _wire_ini(rl, "MAME", body)
    cfg = Config(
        roms_dir=str(tmp_path), hyperspin_dir=str(tmp_path / "hs"),
        rocketlauncher_dir=str(rl),
    )
    status = audit_system_wiring("MAME", cfg)
    assert status is not None
    assert status.is_wired
    assert status.target == "mame"
    assert "taskkill" in status.post_launch


def test_audit_system_wiring_missing_ini(tmp_path):
    cfg = Config(
        roms_dir=str(tmp_path), hyperspin_dir=str(tmp_path / "hs"),
        rocketlauncher_dir=str(tmp_path / "rl"),
    )
    assert audit_system_wiring("MAME", cfg) is None


def test_detect_lightgun_systems_lists_wired_systems(tmp_path):
    rl = tmp_path / "rl"
    _wire_ini(rl, "MAME",
              "[Settings]\nPre_Launch_App=C:\\T\\DemulShooter.exe -target mame\n")
    _wire_ini(rl, "Sega Naomi",
              "[Settings]\nPre_Launch_App=DemulShooter.exe -target demul07a\n")
    _wire_ini(rl, "Nintendo Entertainment System",
              "[Settings]\nDefault_Emulator=RetroArch\n")
    cfg = Config(
        roms_dir=str(tmp_path), hyperspin_dir=str(tmp_path / "hs"),
        rocketlauncher_dir=str(rl),
    )
    found = list(detect_lightgun_wiring(cfg))
    assert found == ["MAME", "Sega Naomi"]


# ─── plan / apply ────────────────────────────────────────────────────────────

def test_plan_wire_system_writes_target_with_equals(tmp_path):
    """DemulShooter reads -target=<name>; with a space it gets no target."""
    rl = tmp_path / "rl"
    _wire_ini(rl, "Sega Model 2", "[Settings]\nDefault_Emulator=Model2\n")
    cfg = Config(
        roms_dir=str(tmp_path / "roms"),
        hyperspin_dir=str(tmp_path / "hs"),
        rocketlauncher_dir=str(rl),
    )
    install = LightgunInstall(
        demulshooter_exe=tmp_path / "tools" / "DemulShooter.exe",
    )
    _touch(install.demulshooter_exe)
    plan = plan_wire_system("Sega Model 2", cfg, install)
    assert plan.target == "model2"
    assert not plan.create_ini
    assert "DemulShooter.exe" in plan.pre_launch_command
    assert "-target=model2" in plan.pre_launch_command
    assert "-target model2" not in plan.pre_launch_command
    assert "taskkill" in plan.post_launch_command


def test_plan_wire_system_refuses_system_without_settings(tmp_path):
    """Generating the system's settings just to add two hook keys used to
    rewrite Rom_Path as a side effect."""
    cfg = Config(
        roms_dir=str(tmp_path / "roms"),
        hyperspin_dir=str(tmp_path / "hs"),
        rocketlauncher_dir=str(tmp_path / "rl"),
    )
    install = LightgunInstall(demulshooter_exe=tmp_path / "DemulShooter.exe")
    _touch(install.demulshooter_exe)
    with pytest.raises(ValueError, match="No RocketLauncher settings"):
        plan_wire_system("Sega Model 2", cfg, install)
    assert not (tmp_path / "rl" / "Settings").exists()


def _folder_layout_cabinet(tmp_path):
    rl = tmp_path / "rl"
    emu_ini = rl / "Settings" / "Sega Naomi" / "Emulators.ini"
    original = (
        "[ROMS]\nDefault_Emulator=Demul\nRom_Path=D:\\Games\\Sega Naomi\n\n"
        "[Demul]\nRom_Extension=zip\n"
    )
    _touch(emu_ini, original)
    cfg = Config(
        roms_dir=str(tmp_path / "roms"),
        hyperspin_dir=str(tmp_path / "hs"),
        rocketlauncher_dir=str(rl),
    )
    install = LightgunInstall(demulshooter_exe=tmp_path / "DemulShooter.exe")
    _touch(install.demulshooter_exe)
    return cfg, install, rl, emu_ini


def test_configure_folder_layout_adds_hooks_to_emulators_ini(tmp_path):
    """Only Settings/<System>/Emulators.ini exists.  apply used to call
    generate_rl_system_ini (rewriting Rom_Path) and then read the missing
    flat Settings/<System>.ini, raising FileNotFoundError."""
    cfg, install, rl, emu_ini = _folder_layout_cabinet(tmp_path)

    plan = plan_wire_system("Sega Naomi", cfg, install)
    assert plan.ini_path == emu_ini
    assert not plan.create_ini
    written = apply_wire_plan(plan, cfg)

    assert written == emu_ini
    body = emu_ini.read_text(encoding="utf-8")
    assert "Rom_Path=D:\\Games\\Sega Naomi" in body  # untouched
    assert "[Demul]\nRom_Extension=zip" in body
    roms = body.split("[Demul]")[0]
    assert "Pre_Launch_App=" in roms and "-target=demul07a" in roms
    assert "Post_Launch_App=" in roms
    assert not (rl / "Settings" / "Sega Naomi.ini").exists()

    status = audit_system_wiring("Sega Naomi", cfg)
    assert status.ini_path == emu_ini
    assert status.target == "demul07a"
    assert list(detect_lightgun_wiring(cfg)) == ["Sega Naomi"]


@pytest.mark.parametrize("hook, target", [
    ('"C:\\T\\DemulShooter.exe" -target=demul07a -rom=confmiss -noresize', "demul07a"),
    ("C:\\T\\DemulShooter.exe -target model2 -noresize", "model2"),
])
def test_audit_reads_target_in_either_form(tmp_path, hook, target):
    rl = tmp_path / "rl"
    _wire_ini(rl, "Sega Model 2", f"[Settings]\nPre_Launch_App={hook}\n")
    cfg = Config(roms_dir=str(tmp_path), hyperspin_dir=str(tmp_path / "hs"),
                 rocketlauncher_dir=str(rl))
    assert audit_system_wiring("Sega Model 2", cfg).target == target


def test_plan_wire_system_unknown_target_requires_override(tmp_path):
    cfg = Config(
        roms_dir=str(tmp_path), hyperspin_dir=str(tmp_path / "hs"),
        rocketlauncher_dir=str(tmp_path / "rl"),
    )
    install = LightgunInstall(
        demulshooter_exe=tmp_path / "DemulShooter.exe",
    )
    _touch(install.demulshooter_exe)
    _wire_ini(tmp_path / "rl", "Nintendo Entertainment System", "[Settings]\n")
    with pytest.raises(ValueError, match="No DemulShooter target"):
        plan_wire_system("Nintendo Entertainment System", cfg, install)
    plan = plan_wire_system(
        "Nintendo Entertainment System", cfg, install,
        target_override="custom_target",
    )
    assert plan.target == "custom_target"


def test_plan_wire_system_detects_existing_replacement(tmp_path):
    rl = tmp_path / "rl"
    body = (
        "[Settings]\n"
        "Pre_Launch_App=C:\\Old\\DemulShooter.exe -target model2 -oldarg\n"
        "Post_Launch_App=echo done\n"
    )
    _wire_ini(rl, "Sega Model 2", body)
    cfg = Config(
        roms_dir=str(tmp_path), hyperspin_dir=str(tmp_path / "hs"),
        rocketlauncher_dir=str(rl),
    )
    install = LightgunInstall(
        demulshooter_exe=tmp_path / "DemulShooter.exe",
    )
    _touch(install.demulshooter_exe)
    plan = plan_wire_system("Sega Model 2", cfg, install)
    assert not plan.create_ini
    assert plan.replace_pre
    assert plan.replace_post


def test_apply_wire_plan_writes_keys_idempotently(tmp_path):
    rl = tmp_path / "rl"
    _wire_ini(rl, "Sega Model 2", "[Settings]\nDefault_Emulator=Model2\n")
    cfg = Config(
        roms_dir=str(tmp_path / "roms"),
        hyperspin_dir=str(tmp_path / "hs"),
        rocketlauncher_dir=str(rl),
    )
    install = LightgunInstall(
        demulshooter_exe=tmp_path / "DemulShooter.exe",
    )
    _touch(install.demulshooter_exe)
    plan = plan_wire_system("Sega Model 2", cfg, install)
    written = apply_wire_plan(plan, cfg)
    body = written.read_text(encoding="utf-8")
    assert "Pre_Launch_App=" in body
    assert "Post_Launch_App=" in body
    assert "-target=model2" in body
    # Re-running should be idempotent (no duplicate keys), and leave the file alone.
    os.utime(written, (1_000_000_000, 1_000_000_000))
    apply_wire_plan(plan, cfg)
    assert written.stat().st_mtime == 1_000_000_000
    body2 = written.read_text(encoding="utf-8")
    assert body2.count("Pre_Launch_App=") == 1
    assert body2.count("Post_Launch_App=") == 1


def test_apply_wire_plan_preserves_unrelated_keys(tmp_path):
    rl = tmp_path / "rl"
    body = (
        "[Settings]\n"
        "Default_Emulator=Model2\n"
        "Rom_Path=C:\\Roms\\Model 2\n"
        "Custom_Field=keep me\n"
        "[Model2]\n"
        "Rom_Path=C:\\Roms\\Model 2\n"
    )
    _wire_ini(rl, "Sega Model 2", body)
    cfg = Config(
        roms_dir=str(tmp_path), hyperspin_dir=str(tmp_path / "hs"),
        rocketlauncher_dir=str(rl),
    )
    install = LightgunInstall(
        demulshooter_exe=tmp_path / "DemulShooter.exe",
    )
    _touch(install.demulshooter_exe)
    plan = plan_wire_system("Sega Model 2", cfg, install)
    apply_wire_plan(plan, cfg)
    after = (rl / "Settings" / "Sega Model 2.ini").read_text(encoding="utf-8")
    assert "Custom_Field=keep me" in after
    assert "[Model2]" in after
    assert "Pre_Launch_App=" in after


def test_default_extra_args_are_sinden_friendly():
    assert "noresize" in DEFAULT_DEMULSHOOTER_ARGS


# ─── _upsert_ini_key direct ───────────────────────────────────────────────────

@pytest.mark.parametrize("body, section, key, value, present, absent", [
    pytest.param("[Settings]\nA=1\n", "Settings", "B", "2",
                 ["A=1", "B=2"], [], id="inserts-when-missing"),
    pytest.param("[Settings]\nA=1\nB=old\n", "Settings", "B", "new",
                 ["B=new"], ["B=old"], id="replaces-existing"),
    pytest.param("[Other]\nX=1\n", "Settings", "B", "2",
                 ["[Other]", "[Settings]", "B=2"], [], id="appends-section-when-missing"),
])
def test_upsert_ini_key(body, section, key, value, present, absent):
    out = _upsert_ini_key(body, section, key, value)
    for needle in present:
        assert needle in out
    for needle in absent:
        assert needle not in out


# ─── config helpers ──────────────────────────────────────────────────────────

def test_lightgun_systems_helpers_round_trip():
    cfg = Config()
    cfg.set_lightgun("MAME", True)
    cfg.set_lightgun("Sega Naomi", True)
    assert cfg.lightgun_systems() == ["MAME", "Sega Naomi"]
    cfg.set_lightgun("MAME", False)
    assert cfg.lightgun_systems() == ["Sega Naomi"]
    # Removing the only flag clears the override entry entirely.
    cfg.set_lightgun("Sega Naomi", False)
    assert cfg.lightgun_systems() == []
    assert "Sega Naomi" not in cfg.system_overrides


@pytest.mark.parametrize("eol", ["\n", "\r\n"])
@pytest.mark.parametrize("prefix", ["", "; comment{eol}Other=1{eol}"])
def test_lightgun_key_replacement_preserves_lines(eol, prefix):
    prefix = prefix.format(eol=eol)
    before = f"[Settings]{eol}{prefix}Pre_Launch_App=old{eol}[Next]{eol}Keep=1{eol}"
    expected = before.replace("Pre_Launch_App=old", "Pre_Launch_App=new")
    assert lightgun._upsert_ini_key(before, "Settings", "Pre_Launch_App", "new") == expected


@pytest.mark.parametrize("eol", ["\n", "\r\n"])
@pytest.mark.parametrize("body", ["[Settings]{eol}", "[Settings]{eol}[Next]{eol}Keep=1{eol}"])
def test_lightgun_insert_into_empty_section_preserves_line_endings(eol, body):
    before = body.format(eol=eol)
    expected = before.replace(f"[Settings]{eol}", f"[Settings]{eol}Pre_Launch_App=new{eol}")
    assert lightgun._upsert_ini_key(before, "Settings", "Pre_Launch_App", "new") == expected


@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_lightgun_insert_keeps_the_blank_line_before_the_next_section(eol):
    before = eol.join(["[ROMS]", "Default_Emulator=Emu", "", "[Emu]", "Keep=1", ""])
    after = eol.join(["[ROMS]", "Default_Emulator=Emu", "Pre_Launch_App=new", "", "[Emu]", "Keep=1", ""])
    assert _upsert_ini_key(before, "ROMS", "Pre_Launch_App", "new") == after


@pytest.mark.parametrize("header", ["  [ROMS]", "[ROMS] ; added by hand", "\t[roms]\t;x"])
def test_lightgun_insert_finds_an_indented_or_commented_section(header):
    before = f"{header}\r\nDefault_Emulator=Emu\r\n"
    assert _upsert_ini_key(before, "ROMS", "Pre_Launch_App", "new") == before + "Pre_Launch_App=new\r\n"


def test_one_unreadable_settings_file_does_not_stop_detect_or_audit(tmp_path, config_home):
    """Both ended with the bare error and told nothing about the other systems."""
    rl = tmp_path / "rl"
    hook = '[ROMS]\nPre_Launch_App="C:\\\\DemulShooter.exe" -target=model2\n'
    _touch(rl / "Settings" / "Sega Model 2" / "Emulators.ini", hook)
    (rl / "Settings" / "Broken Guns" / "Emulators.ini").mkdir(parents=True)     # no file to read
    cfg = Config(rocketlauncher_dir=str(rl))
    cfg.set_lightgun("Broken Guns", True)
    save_config(cfg)

    for args, code in ((["detect"], 0), (["detect", "--apply"], 1), (["audit"], 0)):
        result = CliRunner(env={"COLUMNS": "200"}).invoke(cli, ["lightgun", *args])
        out = " ".join(unstyle(result.output).split())
        assert result.exit_code == code, out
        assert "Broken Guns wasn't checked: couldn't read its settings" in out
        assert "Sega Model 2" in out
    assert load_config().lightgun_systems() == ["Broken Guns", "Sega Model 2"]
