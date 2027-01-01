"""Tests for generate_rl_system_ini + detect_rl_layout.

Three layout scenarios:
  folder — Settings/<system>/Emulators.ini already exists (HyperHQ layout).
  flat   — Settings/<system>.ini already exists (older RL layout).
  new    — neither file exists (first-time generate-config run).

In-place update contract (existing files):
  Only Rom_Path= is changed.  Default_Emulator, Emu_Path, Module, and every
  other key are preserved exactly as set by HyperHQ / RLUI.  This was the
  root cause of the post-migration "Could not find an Emu_path" breakage:
  the old code replaced the file wholesale, overwriting Default_Emulator with
  SpinDoctor's guessed value (RetroArch for any system not in EMULATOR_MAP)
  and adding a bare [<Emulator>] section without Emu_Path, which blocked
  RocketLauncher's fallback lookup to Global Emulators.ini.
"""
from __future__ import annotations

from pathlib import Path

import pytest

import spindoctor.config as config_mod
from spindoctor.config import Config, save_config
from spindoctor.rocketlauncher import detect_rl_layout, generate_rl_system_ini


@pytest.fixture(autouse=True)
def _isolated_config(tmp_path, monkeypatch):
    home = tmp_path / "spindoctor_home"
    home.mkdir()
    monkeypatch.setattr(config_mod, "CONFIG_DIR", home)
    monkeypatch.setattr(config_mod, "CONFIG_FILE", home / "config.json")
    config_mod.reset_override_cache()
    yield
    config_mod.reset_override_cache()


def _make_config(tmp_path: Path) -> tuple[Config, Path]:
    """Return a minimal Config and the RL base directory."""
    roms = tmp_path / "roms"
    rl = tmp_path / "rl"
    (roms / "MAME").mkdir(parents=True)
    (rl / "Settings").mkdir(parents=True)
    cfg = Config(roms_dir=str(roms), rocketlauncher_dir=str(rl))
    save_config(cfg)
    return cfg, rl


# ─── detect_rl_layout ────────────────────────────────────────────────────────


@pytest.mark.parametrize("folder_file, flat_file, expected", [
    pytest.param(True, False, "folder", id="folder-layout"),
    pytest.param(False, True, "flat", id="flat-layout"),
    pytest.param(False, False, "new", id="new-when-neither-exists"),
    # If both files exist, folder layout is reported (checked first).
    pytest.param(True, True, "folder", id="folder-wins-when-both-exist"),
])
def test_detect_rl_layout(tmp_path, folder_file, flat_file, expected):
    settings = tmp_path / "Settings"
    settings.mkdir()
    if folder_file:
        (settings / "MAME").mkdir()
        (settings / "MAME" / "Emulators.ini").write_text("[ROMS]\n", encoding="utf-8")
    if flat_file:
        (settings / "MAME.ini").write_text("[Settings]\n", encoding="utf-8")
    assert detect_rl_layout(settings, "MAME") == expected


# ─── generate_rl_system_ini — folder layout, existing file ───────────────────


def test_folder_layout_updates_emulators_ini(tmp_path):
    """When Settings/MAME/Emulators.ini already exists, only Rom_Path is
    updated and the flat Settings/MAME.ini is NOT created."""
    cfg, rl = _make_config(tmp_path)
    emu_ini = rl / "Settings" / "MAME" / "Emulators.ini"
    emu_ini.parent.mkdir(parents=True)
    emu_ini.write_text("[ROMS]\nDefault_Emulator=MAME\nRom_Path=D:\\old\n",
                       encoding="utf-8")

    written = generate_rl_system_ini("MAME", cfg)

    assert len(written) == 1
    assert written[0] == emu_ini
    body = emu_ini.read_text(encoding="utf-8")
    assert "[ROMS]" in body
    assert "Default_Emulator=MAME" in body
    # Rom_Path updated to the new roms_dir value.
    new_rom_path = str(Path(cfg.roms_dir) / "MAME")
    assert f"Rom_Path={new_rom_path}" in body
    # Flat file must NOT be created.
    assert not (rl / "Settings" / "MAME.ini").exists()


def test_folder_layout_uses_roms_section_not_settings(tmp_path):
    """Folder-layout Emulators.ini must use [ROMS], not [Settings].
    (Tested via the fresh-template path when the file is empty/has no Rom_Path.)"""
    cfg, rl = _make_config(tmp_path)
    emu_ini = rl / "Settings" / "MAME" / "Emulators.ini"
    emu_ini.parent.mkdir(parents=True)
    emu_ini.write_text("", encoding="utf-8")  # no Rom_Path= → fresh template

    generate_rl_system_ini("MAME", cfg)

    body = emu_ini.read_text(encoding="utf-8")
    assert "[ROMS]" in body
    assert "[Settings]" not in body


def test_folder_layout_preserves_default_emulator(tmp_path):
    """generate_rl_system_ini must NOT overwrite Default_Emulator in an
    existing Emulators.ini.

    This is the primary root cause of the post-migration breakage: systems
    whose emulator SpinDoctor doesn't recognize (e.g. SSF for Sega Saturn,
    Mednafen for TurboGrafx-16, NullDC for Dreamcast) had Default_Emulator
    overwritten with the fallback 'RetroArch'.  RocketLauncher then searched
    for RetroArch's Emu_Path, found a bare [RetroArch] section added by
    SpinDoctor (no Emu_Path), stopped its lookup chain, and reported:
    'Could not find an Emu_path for RetroArch'."""
    cfg, rl = _make_config(tmp_path)
    emu_ini = rl / "Settings" / "Sega Saturn" / "Emulators.ini"
    emu_ini.parent.mkdir(parents=True)
    emu_ini.write_text(
        "[ROMS]\nDefault_Emulator=SSF\nRom_Path=D:\\old\\Sega Saturn\n",
        encoding="utf-8",
    )

    generate_rl_system_ini("Sega Saturn", cfg)

    body = emu_ini.read_text(encoding="utf-8")
    # SSF must be preserved — NOT replaced with RetroArch (the fallback guess).
    assert "Default_Emulator=SSF" in body
    assert "Default_Emulator=RetroArch" not in body
    # No [RetroArch] section should be injected.
    assert "[RetroArch]" not in body
    # Rom_Path must be updated.
    new_rom_path = str(Path(cfg.roms_dir) / "Sega Saturn")
    assert f"Rom_Path={new_rom_path}" in body


def test_folder_layout_preserves_emu_path(tmp_path):
    """Emu_Path in an existing [Emulator] section is preserved by the in-place
    update (the line is not touched because only Rom_Path= lines change)."""
    cfg, rl = _make_config(tmp_path)
    emu_ini = rl / "Settings" / "MAME" / "Emulators.ini"
    emu_ini.parent.mkdir(parents=True)
    emu_ini.write_text(
        "[ROMS]\n"
        "Default_Emulator=MAME\n"
        "Rom_Path=D:\\old\\MAME\n"
        "\n"
        "[MAME]\n"
        "Emu_Path=D:\\Arcade\\Emulators\\MAME\\mame64.exe\n"
        "Rom_Path=D:\\old\\MAME\n",
        encoding="utf-8",
    )

    generate_rl_system_ini("MAME", cfg)

    body = emu_ini.read_text(encoding="utf-8")
    assert "Emu_Path=D:\\Arcade\\Emulators\\MAME\\mame64.exe" in body
    assert "Default_Emulator=MAME" in body
    new_rom_path = str(Path(cfg.roms_dir) / "MAME")
    assert f"Rom_Path={new_rom_path}" in body


def test_folder_layout_preserves_module_and_pause_keys(tmp_path):
    """Module= and Pause_*_Keys= from the original file are untouched."""
    cfg, rl = _make_config(tmp_path)
    emu_ini = rl / "Settings" / "MAME" / "Emulators.ini"
    emu_ini.parent.mkdir(parents=True)
    emu_ini.write_text(
        "[ROMS]\n"
        "Default_Emulator=MAME\n"
        "Rom_Path=D:\\old\\MAME\n"
        "\n"
        "[MAME]\n"
        "Emu_Path=..\\.\\Emulators\\MAME\\mame64.exe\n"
        "Rom_Extension=zip|7z|txt\n"
        "Module=MAME.ahk\n"
        "Pause_Save_State_Keys={Shift down}{F7 down}{Shift up}{F7 up}\n"
        "Pause_Load_State_Keys={F7 down}{F7 up}\n",
        encoding="utf-8",
    )

    generate_rl_system_ini("MAME", cfg)

    body = emu_ini.read_text(encoding="utf-8")
    assert "Module=MAME.ahk" in body
    assert "Pause_Save_State_Keys=" in body
    assert "Pause_Load_State_Keys=" in body
    assert "Rom_Extension=zip|7z|txt" in body


def test_no_extra_emulator_section_added_to_minimal_existing_file(tmp_path):
    """When an existing file has no [MAME] section (the normal cabinet format),
    generate_rl_system_ini must not inject one.

    The real cabinet per-system Emulators.ini files contain ONLY:
      [ROMS]
      Default_Emulator=<emulator>
      Rom_Path=<path>
    Adding a bare [<Emulator>] section without Emu_Path causes RocketLauncher
    to stop its lookup chain at the per-system file and fail with
    'Could not find an Emu_path' instead of falling back to Global Emulators.ini."""
    cfg, rl = _make_config(tmp_path)
    emu_ini = rl / "Settings" / "MAME" / "Emulators.ini"
    emu_ini.parent.mkdir(parents=True)
    emu_ini.write_text(
        "[ROMS]\nDefault_Emulator=MAME\nRom_Path=D:\\old\\MAME\n",
        encoding="utf-8",
    )

    generate_rl_system_ini("MAME", cfg)

    body = emu_ini.read_text(encoding="utf-8")
    # Only [ROMS] section — no [MAME] section should be added.
    assert "[MAME]" not in body
    assert "Emu_Path=" not in body


# ─── generate_rl_system_ini — flat layout, existing file ─────────────────────


def test_flat_layout_updates_flat_ini(tmp_path):
    """When Settings/MAME.ini already exists, only Rom_Path is updated and the
    folder-layout file is NOT created."""
    cfg, rl = _make_config(tmp_path)
    flat_ini = rl / "Settings" / "MAME.ini"
    flat_ini.write_text("[Settings]\nDefault_Emulator=MAME\nRom_Path=D:\\old\n",
                        encoding="utf-8")

    written = generate_rl_system_ini("MAME", cfg)

    assert len(written) == 1
    assert written[0] == flat_ini
    body = flat_ini.read_text(encoding="utf-8")
    assert "[Settings]" in body
    new_rom_path = str(Path(cfg.roms_dir) / "MAME")
    assert f"Rom_Path={new_rom_path}" in body
    # Folder-layout file must NOT be created.
    assert not (rl / "Settings" / "MAME" / "Emulators.ini").exists()


def test_flat_layout_preserves_default_emulator(tmp_path):
    """Default_Emulator is preserved for flat-layout files too."""
    cfg, rl = _make_config(tmp_path)
    flat_ini = rl / "Settings" / "Sega Saturn.ini"
    flat_ini.write_text(
        "[Settings]\nDefault_Emulator=SSF\nRom_Path=D:\\old\\Sega Saturn\n",
        encoding="utf-8",
    )

    generate_rl_system_ini("Sega Saturn", cfg)

    body = flat_ini.read_text(encoding="utf-8")
    assert "Default_Emulator=SSF" in body
    assert "Default_Emulator=RetroArch" not in body


def test_flat_layout_preserves_emu_path(tmp_path):
    """Emu_Path is preserved in flat-layout files by the in-place update."""
    cfg, rl = _make_config(tmp_path)
    flat_ini = rl / "Settings" / "MAME.ini"
    flat_ini.write_text(
        "[Settings]\n"
        "Default_Emulator=MAME\n"
        "Rom_Path=D:\\old\\MAME\n"
        "\n"
        "[MAME]\n"
        "Emu_Path=D:\\Arcade\\Emulators\\MAME\\mame64.exe\n"
        "Rom_Path=D:\\old\\MAME\n",
        encoding="utf-8",
    )

    generate_rl_system_ini("MAME", cfg)

    body = flat_ini.read_text(encoding="utf-8")
    assert "Emu_Path=D:\\Arcade\\Emulators\\MAME\\mame64.exe" in body
    new_rom_path = str(Path(cfg.roms_dir) / "MAME")
    assert f"Rom_Path={new_rom_path}" in body


# ─── generate_rl_system_ini — new system ─────────────────────────────────────


def test_new_system_writes_both_files(tmp_path):
    """When neither file exists, both are written so the cabinet works
    regardless of which layout RocketLauncher prefers."""
    cfg, rl = _make_config(tmp_path)

    written = generate_rl_system_ini("MAME", cfg)

    assert len(written) == 2
    emu_ini = rl / "Settings" / "MAME" / "Emulators.ini"
    flat_ini = rl / "Settings" / "MAME.ini"
    assert emu_ini in written
    assert flat_ini in written

    # Folder file uses [ROMS]; flat file uses [Settings].
    emu_body = emu_ini.read_text(encoding="utf-8")
    flat_body = flat_ini.read_text(encoding="utf-8")
    assert "[ROMS]" in emu_body
    assert "[Settings]" in flat_body
    # Both files point at roms_dir/<system>.
    expected = str(Path(cfg.roms_dir) / "MAME")
    assert f"Rom_Path={expected}" in emu_body
    assert f"Rom_Path={expected}" in flat_body


# ─── generate_rl_system_ini — custom rom_path preservation ───────────────────


def test_preserves_valid_custom_rom_path_when_computed_path_absent(tmp_path):
    """When the existing Emulators.ini points at a directory that exists, but
    the computed path (roms_dir/system_name) does not exist, the current value
    is preserved.

    This is the MAME-variant case: 'MAME (Vector)' shares a single ROM
    folder (e.g. J:\\Games\\MAME) rather than having its own sibling folder
    (J:\\Games\\MAME (Vector)), which does not exist.  Prior to this fix,
    generate-config --apply would replace the working path with the
    non-existent variant folder, breaking every MAME (Vector) launch.
    """
    roms = tmp_path / "roms"
    rl = tmp_path / "rl"
    # Only the shared MAME folder exists — MAME (Vector) folder does NOT.
    (roms / "MAME").mkdir(parents=True)
    (rl / "Settings").mkdir(parents=True)
    cfg = Config(roms_dir=str(roms), rocketlauncher_dir=str(rl))
    save_config(cfg)

    shared_path = str(roms / "MAME")
    emu_ini = rl / "Settings" / "MAME (Vector)" / "Emulators.ini"
    emu_ini.parent.mkdir(parents=True)
    emu_ini.write_text(
        f"[ROMS]\nDefault_Emulator=MAME (Vector)\nRom_Path={shared_path}\n",
        encoding="utf-8",
    )

    generate_rl_system_ini("MAME (Vector)", cfg)

    body = emu_ini.read_text(encoding="utf-8")
    # The shared MAME path must be preserved untouched.
    assert f"Rom_Path={shared_path}" in body
    # The non-existent per-variant path must NOT appear.
    bad_path = str(roms / "MAME (Vector)")
    assert bad_path not in body


def test_system_override_rom_path_wins_over_derived_path(tmp_path):
    """A rom_path value in system_overrides takes precedence over the default
    roms_dir/system_name derivation, allowing MAME variants to be configured
    with the shared ROM folder once instead of relying on the auto-preserve
    heuristic."""
    roms = tmp_path / "roms"
    rl = tmp_path / "rl"
    override_dir = tmp_path / "shared" / "MAME"
    override_dir.mkdir(parents=True)
    (rl / "Settings").mkdir(parents=True)
    cfg = Config(roms_dir=str(roms), rocketlauncher_dir=str(rl))
    cfg.system_overrides = {"MAME (Vector)": {"rom_path": str(override_dir)}}
    save_config(cfg)

    generate_rl_system_ini("MAME (Vector)", cfg)

    emu_ini = rl / "Settings" / "MAME (Vector)" / "Emulators.ini"
    body = emu_ini.read_text(encoding="utf-8")
    assert f"Rom_Path={override_dir}" in body
    assert str(roms / "MAME (Vector)") not in body


def test_custom_path_guard_skipped_when_computed_path_exists(tmp_path):
    """When the computed path exists (a real migration — ROMs moved to a new
    drive), the preserve guard does not fire: the path is updated normally."""
    roms = tmp_path / "roms"
    rl = tmp_path / "rl"
    # Both the old and new ROM directories exist.
    old_path = tmp_path / "old_roms" / "MAME"
    old_path.mkdir(parents=True)
    (roms / "MAME").mkdir(parents=True)
    (rl / "Settings").mkdir(parents=True)
    cfg = Config(roms_dir=str(roms), rocketlauncher_dir=str(rl))
    save_config(cfg)

    emu_ini = rl / "Settings" / "MAME" / "Emulators.ini"
    emu_ini.parent.mkdir(parents=True)
    emu_ini.write_text(
        f"[ROMS]\nDefault_Emulator=MAME\nRom_Path={old_path}\n",
        encoding="utf-8",
    )

    generate_rl_system_ini("MAME", cfg)

    body = emu_ini.read_text(encoding="utf-8")
    new_path = str(roms / "MAME")
    # New path exists → guard does not fire → path is updated.
    assert f"Rom_Path={new_path}" in body
    assert str(old_path) not in body


# ─── MAME-variant auto-detection ─────────────────────────────────────────────


def test_mame_variant_name_falls_back_to_mame_rom_path(tmp_path):
    """New Emulators.ini for 'MAME (Vector)' uses roms_dir/MAME when the
    per-variant folder doesn't exist but roms_dir/MAME does."""
    roms = tmp_path / "roms"
    rl = tmp_path / "rl"
    (roms / "MAME").mkdir(parents=True)   # only the shared folder exists
    (rl / "Settings").mkdir(parents=True)
    cfg = Config(roms_dir=str(roms), rocketlauncher_dir=str(rl))
    save_config(cfg)

    generate_rl_system_ini("MAME (Vector)", cfg)

    emu_ini = rl / "Settings" / "MAME (Vector)" / "Emulators.ini"
    body = emu_ini.read_text(encoding="utf-8")
    assert f"Rom_Path={roms / 'MAME'}" in body
    assert str(roms / "MAME (Vector)") not in body


def test_mame_emulator_guard_preserves_relative_rom_path_when_valid(tmp_path):
    """When a MAME-family system has a relative Rom_Path that still resolves to
    a real directory (relative to RL root), the path is left untouched."""
    roms = tmp_path / "roms"
    rl = tmp_path / "rl"
    (roms / "MAME").mkdir(parents=True)
    (rl / "Settings").mkdir(parents=True)
    # Create the directory the relative path resolves to (../Games/Mame/roms
    # relative to rl root = tmp_path/Games/Mame/roms).
    valid_target = tmp_path / "Games" / "Mame" / "roms"
    valid_target.mkdir(parents=True)
    cfg = Config(roms_dir=str(roms), rocketlauncher_dir=str(rl))
    save_config(cfg)

    emu_ini = rl / "Settings" / "MAME Atari Classics" / "Emulators.ini"
    emu_ini.parent.mkdir(parents=True)
    relative_path = "../Games/Mame/roms"
    emu_ini.write_text(
        f"[ROMS]\nDefault_Emulator=MAME\nRom_Path={relative_path}\n",
        encoding="utf-8",
    )

    generate_rl_system_ini("MAME Atari Classics", cfg)

    body = emu_ini.read_text(encoding="utf-8")
    assert f"Rom_Path={relative_path}" in body


def test_mame_emulator_guard_updates_stale_relative_rom_path(tmp_path):
    """When a MAME-family system has a relative Rom_Path that no longer resolves
    (e.g. ROMs were moved from D: to J:), the path is replaced with
    roms_dir/MAME rather than preserving a broken relative path."""
    roms = tmp_path / "roms"
    rl = tmp_path / "rl"
    (roms / "MAME").mkdir(parents=True)
    (rl / "Settings").mkdir(parents=True)
    # The target of the relative path does NOT exist — simulates ROMs moved
    # to a different drive after the backup was taken.
    cfg = Config(roms_dir=str(roms), rocketlauncher_dir=str(rl))
    save_config(cfg)

    emu_ini = rl / "Settings" / "4-Player Games" / "Emulators.ini"
    emu_ini.parent.mkdir(parents=True)
    emu_ini.write_text(
        "[ROMS]\nDefault_Emulator=MAME\nRom_Path=..\\Games\\MAME\n",
        encoding="utf-8",
    )

    generate_rl_system_ini("4-Player Games", cfg)

    body = emu_ini.read_text(encoding="utf-8")
    assert f"Rom_Path={roms / 'MAME'}" in body


def test_non_mame_named_system_with_mame_emulator_uses_mame_fallback(tmp_path):
    """Systems like '4-Player Games' that use a MAME-family emulator but have
    no 'MAME' in their name fall back to roms_dir/MAME when neither their own
    folder nor the computed path exists."""
    roms = tmp_path / "roms"
    rl = tmp_path / "rl"
    (roms / "MAME").mkdir(parents=True)   # J:\Games\MAME exists
    (rl / "Settings").mkdir(parents=True)
    cfg = Config(roms_dir=str(roms), rocketlauncher_dir=str(rl))
    save_config(cfg)

    emu_ini = rl / "Settings" / "4-Player Games" / "Emulators.ini"
    emu_ini.parent.mkdir(parents=True)
    emu_ini.write_text(
        "[ROMS]\nDefault_Emulator=MAME (XBOX 4P DSW)\nRom_Path=J:\\Games\\4-Player Games\n",
        encoding="utf-8",
    )

    generate_rl_system_ini("4-Player Games", cfg)

    body = emu_ini.read_text(encoding="utf-8")
    assert f"Rom_Path={roms / 'MAME'}" in body
    assert "J:\\Games\\4-Player Games" not in body


def test_guess_emulator_returns_mame_for_mame_variant_names(tmp_path):
    """guess_emulator() returns 'MAME' for system names containing the word
    'MAME', without requiring an exact match in EMULATOR_MAP."""
    from spindoctor.rocketlauncher import guess_emulator
    assert guess_emulator("MAME (Vector)") == "MAME"
    assert guess_emulator("MAME Atari Classics") == "MAME"
    assert guess_emulator("MAME") == "MAME"
    assert guess_emulator("4-Player Games") == "RetroArch"  # unchanged


# ── Daphne-family emulator-family fallback ────────────────────────────────────

def test_daphne_family_new_ini_falls_back_to_daphne_folder(tmp_path):
    """New INI for a Daphne-family system (e.g. 'American Laser Games') falls
    back to roms_dir/Daphne when the system-named folder doesn't exist."""
    roms = tmp_path / "roms"
    rl = tmp_path / "rl"
    (roms / "Daphne").mkdir(parents=True)   # J:\Games\Daphne exists
    (rl / "Settings").mkdir(parents=True)
    cfg = Config(roms_dir=str(roms), rocketlauncher_dir=str(rl))
    save_config(cfg)

    generate_rl_system_ini("American Laser Games", cfg)

    emu_ini = rl / "Settings" / "American Laser Games" / "Emulators.ini"
    body = emu_ini.read_text(encoding="utf-8")
    assert f"Rom_Path={roms / 'Daphne'}" in body
    assert "American Laser Games" not in body.split("Rom_Path=", 1)[1].split("\n")[0]


def test_daphne_family_existing_ini_falls_back_to_daphne_folder(tmp_path):
    """Existing INI with Default_Emulator=Daphne Singe falls back to
    roms_dir/Daphne when the current Rom_Path doesn't exist."""
    roms = tmp_path / "roms"
    rl = tmp_path / "rl"
    (roms / "Daphne").mkdir(parents=True)
    (rl / "Settings").mkdir(parents=True)
    cfg = Config(roms_dir=str(roms), rocketlauncher_dir=str(rl))
    save_config(cfg)

    emu_ini = rl / "Settings" / "American Laser Games" / "Emulators.ini"
    emu_ini.parent.mkdir(parents=True)
    emu_ini.write_text(
        "[ROMS]\nDefault_Emulator=Daphne Singe\nRom_Path=J:\\Games\\American Laser Games\n",
        encoding="utf-8",
    )

    generate_rl_system_ini("American Laser Games", cfg)

    body = emu_ini.read_text(encoding="utf-8")
    assert f"Rom_Path={roms / 'Daphne'}" in body
    assert "Daphne Singe" in body                    # Default_Emulator preserved
    assert "J:\\Games\\American Laser Games" not in body


def test_daphne_family_existing_ini_preserves_valid_custom_path(tmp_path):
    """When the existing Rom_Path IS a valid directory, it is preserved even
    for Daphne-family systems — the fallback only fires when the path is gone."""
    roms = tmp_path / "roms"
    rl = tmp_path / "rl"
    custom_alg = tmp_path / "games" / "American Laser Games"
    custom_alg.mkdir(parents=True)           # ALG folder EXISTS
    (roms / "Daphne").mkdir(parents=True)
    (rl / "Settings").mkdir(parents=True)
    cfg = Config(roms_dir=str(roms), rocketlauncher_dir=str(rl))
    save_config(cfg)

    emu_ini = rl / "Settings" / "American Laser Games" / "Emulators.ini"
    emu_ini.parent.mkdir(parents=True)
    emu_ini.write_text(
        f"[ROMS]\nDefault_Emulator=Daphne Singe\nRom_Path={custom_alg}\n",
        encoding="utf-8",
    )

    generate_rl_system_ini("American Laser Games", cfg)

    body = emu_ini.read_text(encoding="utf-8")
    assert f"Rom_Path={custom_alg}" in body           # original path preserved
    assert str(roms / "Daphne") not in body


def test_get_emulator_family_folder_matches_daphne_variants():
    """_get_emulator_family_folder matches any Daphne-prefix emulator name."""
    from spindoctor.rocketlauncher import _get_emulator_family_folder
    assert _get_emulator_family_folder("Daphne") == "Daphne"
    assert _get_emulator_family_folder("Daphne Singe") == "Daphne"
    assert _get_emulator_family_folder("Daphne Singe (WoW Action Max)") == "Daphne"
    assert _get_emulator_family_folder("MAME") is None
    assert _get_emulator_family_folder("RetroArch") is None


# ── Rom_Path rebase: subfolders and |-separated paths ─────────────────────────


def _rom_paths(ini: Path) -> list[str]:
    """Every Rom_Path= value in *ini*, in file order."""
    return [
        line.split("=", 1)[1]
        for line in ini.read_text(encoding="utf-8").splitlines()
        if line.lower().startswith("rom_path=")
    ]


def test_rom_drive_move_keeps_rom_path_subfolder(tmp_path):
    """J:\\Games\\Sega Dreamcast\\roms with ROMs moved to roms_dir must become
    roms_dir/Sega Dreamcast/roms, not roms_dir/Sega Dreamcast."""
    cfg, rl = _make_config(tmp_path)
    roms = Path(cfg.roms_dir)
    (roms / "Sega Dreamcast" / "roms").mkdir(parents=True)
    emu_ini = rl / "Settings" / "Sega Dreamcast" / "Emulators.ini"
    emu_ini.parent.mkdir(parents=True)
    emu_ini.write_text(
        "[ROMS]\nDefault_Emulator=Demul\nRom_Path=J:\\Games\\Sega Dreamcast\\roms\n",
        encoding="utf-8",
    )

    generate_rl_system_ini("Sega Dreamcast", cfg)

    assert _rom_paths(emu_ini) == [str(roms / "Sega Dreamcast" / "roms")]
    assert "Default_Emulator=Demul" in emu_ini.read_text(encoding="utf-8")


def test_rom_drive_move_rebases_every_element_of_multi_path(tmp_path):
    cfg, rl = _make_config(tmp_path)
    roms = Path(cfg.roms_dir)
    ps1 = roms / "Sony Playstation"
    (ps1 / "MultiDisc").mkdir(parents=True)
    (ps1 / "_Gun Games").mkdir()
    emu_ini = rl / "Settings" / "Sony Playstation" / "Emulators.ini"
    emu_ini.parent.mkdir(parents=True)
    emu_ini.write_text(
        "[ROMS]\nDefault_Emulator=ePSXe\n"
        "Rom_Path=J:\\Games\\Sony Playstation|J:\\Games\\Sony Playstation\\MultiDisc"
        "|J:\\Games\\Sony Playstation\\_Gun Games\n",
        encoding="utf-8",
    )

    generate_rl_system_ini("Sony Playstation", cfg)

    assert _rom_paths(emu_ini) == [
        f"{ps1}|{ps1 / 'MultiDisc'}|{ps1 / '_Gun Games'}",
    ]


def test_multi_path_left_untouched_when_every_element_exists(tmp_path):
    """Path("a|b|c").is_dir() is always False, so every multi-path value used
    to be replaced with the single roms_dir/<System> folder."""
    cfg, rl = _make_config(tmp_path)
    # Relative elements resolve from the RL root: rl/../Games == tmp/Games.
    games = tmp_path / "Games" / "Sony Playstation"
    (games / "MultiDisc").mkdir(parents=True)
    (games / "_Gun Games").mkdir()
    emu_ini = rl / "Settings" / "Sony Playstation" / "Emulators.ini"
    emu_ini.parent.mkdir(parents=True)
    original = (
        "[ROMS]\nDefault_Emulator=ePSXe\n"
        "Rom_Path=../Games/Sony Playstation|../Games/Sony Playstation/MultiDisc"
        "|../Games/Sony Playstation/_Gun Games\n"
    )
    emu_ini.write_text(original, encoding="utf-8")

    written = generate_rl_system_ini("Sony Playstation", cfg)

    assert written == [emu_ini]
    assert emu_ini.read_text(encoding="utf-8") == original


def test_multi_path_keeps_element_that_cannot_be_rebased(tmp_path):
    """A stale element with no counterpart under roms_dir stays in the value
    rather than silently disappearing."""
    cfg, rl = _make_config(tmp_path)
    ps1 = Path(cfg.roms_dir) / "Sony Playstation"
    ps1.mkdir()
    emu_ini = rl / "Settings" / "Sony Playstation" / "Emulators.ini"
    emu_ini.parent.mkdir(parents=True)
    emu_ini.write_text(
        "[ROMS]\nDefault_Emulator=ePSXe\n"
        "Rom_Path=J:\\Games\\Sony Playstation|J:\\Games\\Sony Playstation\\_Gun Games\n",
        encoding="utf-8",
    )

    generate_rl_system_ini("Sony Playstation", cfg)

    assert _rom_paths(emu_ini) == [f"{ps1}|J:\\Games\\Sony Playstation\\_Gun Games"]


def test_subfolder_is_not_rebased_onto_unrelated_top_level_folder(tmp_path):
    """roms_dir/_Gun Games belongs to some other wheel; the PS1 gun-games
    element must not be pointed at it just because the leaf names match."""
    cfg, rl = _make_config(tmp_path)
    roms = Path(cfg.roms_dir)
    ps1 = roms / "Sony Playstation"
    ps1.mkdir()
    (roms / "_Gun Games").mkdir()
    emu_ini = rl / "Settings" / "Sony Playstation" / "Emulators.ini"
    emu_ini.parent.mkdir(parents=True)
    emu_ini.write_text(
        "[ROMS]\nDefault_Emulator=ePSXe\n"
        "Rom_Path=J:\\Games\\Sony Playstation|J:\\Games\\Sony Playstation\\_Gun Games\n",
        encoding="utf-8",
    )

    generate_rl_system_ini("Sony Playstation", cfg)

    assert _rom_paths(emu_ini) == [f"{ps1}|J:\\Games\\Sony Playstation\\_Gun Games"]


def test_roms_subfolder_is_not_rebased_onto_top_level_roms_folder(tmp_path):
    cfg, rl = _make_config(tmp_path)
    roms = Path(cfg.roms_dir)
    (roms / "Sega Saturn").mkdir()
    (roms / "roms").mkdir()
    emu_ini = rl / "Settings" / "Sega Saturn" / "Emulators.ini"
    emu_ini.parent.mkdir(parents=True)
    emu_ini.write_text(
        "[ROMS]\nDefault_Emulator=SSF\nRom_Path=J:\\Games\\Sega Saturn\\roms\n",
        encoding="utf-8",
    )

    generate_rl_system_ini("Sega Saturn", cfg)

    assert _rom_paths(emu_ini) == [str(roms / "Sega Saturn")]


def test_flat_layout_rom_drive_move_keeps_subfolder(tmp_path):
    cfg, rl = _make_config(tmp_path)
    roms = Path(cfg.roms_dir)
    (roms / "Sega Dreamcast" / "roms").mkdir(parents=True)
    flat_ini = rl / "Settings" / "Sega Dreamcast.ini"
    flat_ini.write_text(
        "[Settings]\nDefault_Emulator=Demul\nRom_Path=J:\\Games\\Sega Dreamcast\\roms\n",
        encoding="utf-8",
    )

    generate_rl_system_ini("Sega Dreamcast", cfg)

    assert _rom_paths(flat_ini) == [str(roms / "Sega Dreamcast" / "roms")]


# ── PCLauncher systems ────────────────────────────────────────────────────────


def _pc_games_ini(rl: Path) -> Path:
    emu_ini = rl / "Settings" / "PC Games" / "Emulators.ini"
    emu_ini.parent.mkdir(parents=True)
    emu_ini.write_text(
        "[ROMS]\nDefault_Emulator=PCLauncher\nRom_Path=J:\\Games\\PC Games\n",
        encoding="utf-8",
    )
    return emu_ini


@pytest.mark.parametrize("placeholder_dir", ["missing", "empty"])
def test_pclauncher_without_placeholder_inis_is_updated_in_place(
    tmp_path, capsys, placeholder_dir,
):
    """Rewriting a PCLauncher wheel to Rom_Path=Modules\\PCLauncher\\<system>
    with Rom_Extension=ini makes every game unlaunchable when that folder
    holds no per-game INIs. The existing file is rebased in place instead."""
    cfg, rl = _make_config(tmp_path)
    (Path(cfg.roms_dir) / "PC Games").mkdir()
    if placeholder_dir == "empty":
        (rl / "Modules" / "PCLauncher" / "PC Games").mkdir(parents=True)
    emu_ini = _pc_games_ini(rl)

    written = generate_rl_system_ini("PC Games", cfg)

    assert written == [emu_ini]
    body = emu_ini.read_text(encoding="utf-8")
    assert _rom_paths(emu_ini) == [str(Path(cfg.roms_dir) / "PC Games")]
    assert "Rom_Extension=ini" not in body
    assert "Modules" not in body
    assert not (rl / "Settings" / "PC Games.ini").exists()
    assert "no per-game INIs" in capsys.readouterr().err


def test_pclauncher_with_placeholder_inis_uses_placeholder_layout(tmp_path):
    cfg, rl = _make_config(tmp_path)
    placeholders = rl / "Modules" / "PCLauncher" / "PC Games"
    placeholders.mkdir(parents=True)
    (placeholders / "Half-Life.ini").write_text("[Half-Life]\n", encoding="utf-8")
    emu_ini = _pc_games_ini(rl)

    generate_rl_system_ini("PC Games", cfg)

    flat_ini = rl / "Settings" / "PC Games.ini"
    for ini in (emu_ini, flat_ini):
        assert set(_rom_paths(ini)) == {str(placeholders)}
        assert "Rom_Extension=ini" in ini.read_text(encoding="utf-8")


def test_new_pclauncher_system_gets_placeholder_layout(tmp_path):
    cfg, rl = _make_config(tmp_path)

    generate_rl_system_ini("PC Games", cfg)

    placeholders = rl / "Modules" / "PCLauncher" / "PC Games"
    for ini in (rl / "Settings" / "PC Games" / "Emulators.ini", rl / "Settings" / "PC Games.ini"):
        assert set(_rom_paths(ini)) == {str(placeholders)}


# ── Working settings are edited in place, or not at all ───────────────────────


_LAYOUTS = pytest.mark.parametrize("name, section", [
    ("Sega Saturn/Emulators.ini", "ROMS"), ("Sega Saturn.ini", "Settings")], ids=["folder", "flat"])


def _saturn(rl: Path, name: str, text: str) -> Path:
    ini = rl / "Settings" / name
    ini.parent.mkdir(parents=True, exist_ok=True)
    ini.write_bytes(text.replace("\n", "\r\n").encode("utf-8"))
    return ini


@_LAYOUTS
def test_spaces_around_the_equals_sign_are_read_and_kept(tmp_path, name, section):
    """RocketLauncher reads ``Rom_Path = x``; taken for a file with no
    Rom_Path, it was replaced with a template for a guessed emulator."""
    cfg, rl = _make_config(tmp_path)
    (Path(cfg.roms_dir) / "Sega Saturn").mkdir()
    text = (f"; set up by hand\n[{section}]\nDefault_Emulator = SSF\nRom_Path = {{}}\n\n"
            "[SSF]\nEmu_Path = C:\\SSF\\SSF.exe\nRom_Extension = cue\n")
    ini = _saturn(rl, name, text.format("J:\\Games\\Sega Saturn"))

    generate_rl_system_ini("Sega Saturn", cfg)

    moved = text.format(Path(cfg.roms_dir) / "Sega Saturn").replace("\n", "\r\n").encode("utf-8")
    assert ini.read_bytes() == moved
    generate_rl_system_ini("Sega Saturn", cfg)
    assert ini.read_bytes() == moved


@_LAYOUTS
@pytest.mark.parametrize("has_folder", [True, False])
def test_settings_without_a_rom_path_gain_one_line_at_most(tmp_path, name, section, has_folder):
    cfg, rl = _make_config(tmp_path)
    folder = Path(cfg.roms_dir) / "Sega Saturn"
    text = f"[{section}]\nDefault_Emulator=SSF\n{{}}\n[SSF]\nEmu_Path=C:\\SSF\\SSF.exe\n"
    ini = _saturn(rl, name, text.format(""))
    if has_folder:
        folder.mkdir()

    assert generate_rl_system_ini("Sega Saturn", cfg) == [ini]

    added = f"Rom_Path={folder}\n" if has_folder else ""
    assert ini.read_bytes() == text.format(added).replace("\n", "\r\n").encode("utf-8")


def test_another_emulators_rom_path_is_not_overwritten(tmp_path):
    cfg, rl = _make_config(tmp_path)
    saturn = Path(cfg.roms_dir) / "Sega Saturn"
    saturn.mkdir()
    ini = _saturn(rl, "Sega Saturn/Emulators.ini",
                  "[ROMS]\nDefault_Emulator=SSF\nRom_Path=J:\\Games\\Sega Saturn\n"
                  "[SSF]\nRom_Path=J:\\Games\\Sega Saturn\n[Kronos]\nRom_Path=K:\\Hacks\n")

    generate_rl_system_ini("Sega Saturn", cfg)

    assert _rom_paths(ini) == [str(saturn), str(saturn), "K:\\Hacks"]


def test_a_new_wheel_finds_its_emulator_in_the_global_settings(tmp_path):
    """An emulator section without Emu_Path in the wheel's own file ends
    RocketLauncher's search there: "Could not find an Emu_path"."""
    from spindoctor.rl_rom_paths import _RomLookup

    cfg, rl = _make_config(tmp_path)
    (rl / "Settings" / "Global Emulators.ini").write_text(
        "[MAME]\nEmu_Path=C:\\MAME\\mame.exe\nRom_Extension=zip\n", encoding="utf-8")

    folder_ini, flat_ini = generate_rl_system_ini("MAME", cfg)

    source = _RomLookup(rl).source("MAME")
    assert (source.emu_path, source.exts) == ("C:\\MAME\\mame.exe", ["zip"])
    folder_ini.unlink()   # the flat file is the one an older RocketLauncher reads
    assert _RomLookup(rl).source("MAME").emu_path == "C:\\MAME\\mame.exe"
    assert flat_ini.exists()


@pytest.fixture
def cabinet(tmp_path):
    """Live settings for four wheels; the ROMs moved from J: to roms_dir."""
    cfg, rl = _make_config(tmp_path)
    cfg.hyperspin_dir = str(tmp_path / "hs")
    save_config(cfg)
    for system in ("Sega Saturn", "Sega Dreamcast", "Toolkit", "PC Games"):
        (tmp_path / "hs" / "Databases" / system).mkdir(parents=True)
        (Path(cfg.roms_dir) / system).mkdir()
    placeholders = rl / "Modules" / "PCLauncher" / "PC Games"
    placeholders.mkdir(parents=True)
    (placeholders / "Half-Life.ini").write_text("[Half-Life]\n", encoding="utf-8")
    inis = {
        "Sega Saturn": "[ROMS]\nDefault_Emulator=SSF\nRom_Path=J:\\Games\\Sega Saturn\n[SSF]\nEmu_Path=C:\\SSF.exe\n",
        "Sega Dreamcast": f"[ROMS]\nDefault_Emulator=Demul\nRom_Path={Path(cfg.roms_dir) / 'Sega Dreamcast'}\n",
        "Toolkit": "[ROMS]\nDefault_Emulator = PCLauncher\nRom_Path = J:\\Utilities\n",
        "PC Games": "[ROMS]\nDefault_Emulator=PCLauncher\nRom_Path=J:\\Games\\PC Games\n"
                    "[PCLauncher]\nRom_Extension=exe\nPause_Save_State_Keys={F5}\n",
    }
    paths = {system: _saturn(rl, f"{system}/Emulators.ini", text) for system, text in inis.items()}
    paths["PC Games flat"] = _saturn(rl, "PC Games.ini", "[Settings]\nDefault_Emulator=PCLauncher\nRom_Path=old\n")
    return cfg, rl, paths


def _generate(*args):
    from click.testing import CliRunner

    from spindoctor.cli import cli

    result = CliRunner().invoke(cli, ["generate-config", "--no-main-menu", "--no-global-emulators", *args],
                                catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return result.output


def test_staged_settings_are_the_live_ones_with_only_rom_path_changed(tmp_path, cabinet):
    """--output-dir wrote a template for the guessed emulator, which replaced
    the wheel's working settings once copied in."""
    cfg, rl, live = cabinet
    before = {path: path.read_bytes() for path in live.values()}
    out = tmp_path / "staged"

    _generate("--all", "--output-dir", str(out), "--apply")

    staged = out / "Settings"
    assert (staged / "Sega Saturn" / "Emulators.ini").read_bytes() == before[live["Sega Saturn"]].replace(
        b"J:\\Games\\Sega Saturn", str(Path(cfg.roms_dir) / "Sega Saturn").encode())
    # Nothing to change: nothing to copy in.
    assert not (staged / "Sega Dreamcast").exists() and not (staged / "Toolkit").exists()
    # The staged PC wheel points at the live INIs, which the staging folder has no copy of.
    assert str(rl / "Modules" / "PCLauncher" / "PC Games") in (
        staged / "PC Games" / "Emulators.ini").read_text(encoding="utf-8")
    assert {path: path.read_bytes() for path in live.values()} == before


def test_every_changed_settings_file_is_backed_up_and_keeps_its_other_keys(cabinet):
    _cfg, rl, live = cabinet
    before = {name: path.read_bytes() for name, path in live.items()}

    _generate("--all", "--apply")

    after = {name: path.read_bytes() for name, path in live.items()}
    changed = {name for name in live if after[name] != before[name]}
    assert changed == {"Sega Saturn", "PC Games", "PC Games flat"}
    backups = sorted(path.read_bytes() for path in (rl / "Settings").rglob("*.bak"))
    assert backups == sorted(before[name] for name in changed)
    assert b"[PCLauncher]\r\nRom_Extension=ini\r\nPause_Save_State_Keys={F5}\r\n" in after["PC Games"]
    _generate("--all", "--apply")
    assert len(list((rl / "Settings").rglob("*.bak"))) == len(changed)


def test_a_pc_wheel_set_up_for_another_emulator_keeps_it(cabinet):
    _cfg, _rl, live = cabinet
    text = b"[ROMS]\r\nDefault_Emulator=TeknoParrot\r\nRom_Path=C:\\\r\n"
    live["PC Games"].write_bytes(text)
    _generate("--system", "PC Games", "--apply")
    assert b"Default_Emulator=TeknoParrot" in live["PC Games"].read_bytes()
    assert b"Rom_Extension" not in live["PC Games"].read_bytes()
