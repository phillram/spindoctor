"""`spindoctor pc-set`: set PCLauncher keys in games' launch INIs.

A temp cabinet (CliRunner, temp HOME) with a "Doom" wheel; the INIs are
written as bytes so each test can check that everything it didn't ask to
change stays byte for byte.
"""
from __future__ import annotations

import pytest
from click.testing import CliRunner

import spindoctor.config as config_mod
import spindoctor.matcher as matcher_mod
import spindoctor.pc_titles as pc_titles_mod
from spindoctor.cli import cli

GZDOOM = "C:\\Ports\\gzdoom\\gzdoom.exe"
UZDOOM = "C:\\Ports\\uzdoom\\uzdoom.exe"


@pytest.fixture
def cab(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(config_mod, "CONFIG_DIR", home / ".spindoctor")
    monkeypatch.setattr(config_mod, "CONFIG_FILE", home / ".spindoctor" / "config.json")
    monkeypatch.setattr(pc_titles_mod, "CACHE_DIR", home / ".spindoctor" / "pc_titles_cache")
    monkeypatch.setattr(matcher_mod, "CACHE_DIR", home / ".spindoctor" / "match_cache")
    monkeypatch.setattr(matcher_mod, "MEDIA_CACHE_DIR", home / ".spindoctor" / "media_pick_cache")
    config_mod.reset_override_cache()

    roms = tmp_path / "roms"
    hs = tmp_path / "hyperspin"
    rl = tmp_path / "rocketlauncher"
    for d in (roms, hs / "Databases" / "Doom", hs / "Media", rl / "Settings",
              rl / "Modules" / "PCLauncher" / "Doom"):
        d.mkdir(parents=True)
    games = ("Doom II", "Heretic", "Hexen: Beyond Heretic", "Final Doom")
    (hs / "Databases" / "Doom" / "Doom.xml").write_text(
        "<menu>" + "".join(f'<game name="{g}"/>' for g in games) + "</menu>", encoding="utf-8")
    config_mod.save_config(config_mod.Config(
        roms_dir=str(roms), hyperspin_dir=str(hs), rocketlauncher_dir=str(rl),
        emulators_dir=str(tmp_path / "emulators"),
    ))
    yield {"rl": rl, "tmp": tmp_path, "pc": rl / "Modules" / "PCLauncher"}
    config_mod.reset_override_cache()


def _run(*args):
    return CliRunner().invoke(cli, ["pc-set", *args], catch_exceptions=False)


def _flat(text: str) -> str:
    return " ".join(text.split())


def _per_game(cab, name: str, data: bytes):
    path = cab["pc"] / "Doom" / f"{name}.ini"
    path.write_bytes(data)
    return path


def _baks(folder):
    return sorted(p.name for p in folder.glob("*.bak"))


# ── the INI edit ─────────────────────────────────────────────────────────────

def test_dry_run_shows_old_and_new_and_writes_nothing(cab):
    data = b"[Doom II]\r\nApplication=" + GZDOOM.encode() + b"\r\nParameters=-iwad DOOM2.WAD\r\n"
    ini = _per_game(cab, "Doom II", data)

    result = _run("Doom", "Doom II", "--set", "Parameters=-iwad DOOM2.WAD -file nrftl.wad")

    assert result.exit_code == 0, result.output
    out = _flat(result.output)
    assert "DRY RUN" in out
    assert "Parameters: -iwad DOOM2.WAD → -iwad DOOM2.WAD -file nrftl.wad" in out
    assert "1 game(s) would change in 1 INI file(s), 0 already as asked, 0 skipped." in out
    assert ini.read_bytes() == data
    assert _baks(ini.parent) == []


def test_apply_changes_keys_in_place_and_adds_new_ones_at_end_of_section(cab):
    system_ini = cab["pc"] / "Doom.ini"
    system_ini.write_bytes(
        b"; Doom wheel\r\n"
        b"[Doom II]\r\n"
        b"Application=" + GZDOOM.encode() + b"\r\n"
        b"Parameters = -iwad DOOM2.WAD\r\n"
        b"\r\n"
        b"[Heretic]\r\n"
        b"Application=" + GZDOOM.encode() + b"\r\n"
        b"Parameters=-iwad HERETIC.WAD\r\n"
    )

    result = _run("Doom", "Doom II", "--apply",
                  "--set", "parameters=-iwad DOOM2.WAD -file nrftl.wad",
                  "--set", "exitmethod=process close application")

    assert result.exit_code == 0, result.output
    assert system_ini.read_bytes() == (
        b"; Doom wheel\r\n"
        b"[Doom II]\r\n"
        b"Application=" + GZDOOM.encode() + b"\r\n"
        b"Parameters = -iwad DOOM2.WAD -file nrftl.wad\r\n"
        b"ExitMethod=Process Close Application\r\n"
        b"\r\n"
        b"[Heretic]\r\n"
        b"Application=" + GZDOOM.encode() + b"\r\n"
        b"Parameters=-iwad HERETIC.WAD\r\n"
    )
    assert "1 game(s) changed in 1 INI file(s)" in _flat(result.output)
    assert len(_baks(cab["pc"])) == 1          # backup_before_modify


def test_second_run_is_already_as_asked(cab):
    ini = _per_game(cab, "Doom II", b"[Doom II]\r\nApplication=" + GZDOOM.encode() + b"\r\n")
    assert _run("Doom", "Doom II", "--set", "ExitMethod=InGame", "--apply").exit_code == 0
    after = ini.read_bytes()

    result = _run("Doom", "Doom II", "--set", "ExitMethod=InGame", "--apply")

    assert result.exit_code == 0, result.output
    assert "0 game(s) changed in 0 INI file(s), 1 already as asked" in _flat(result.output)
    assert ini.read_bytes() == after


def test_empty_value_takes_the_key_out_with_its_later_lines(cab):
    ini = _per_game(cab, "Doom II", (
        "[Doom II]\r\nApplication=" + GZDOOM + "\r\nFadeTitle=ahk_class X\r\n"
        "; keep me\r\nfadetitle=ahk_class Y\r\nExitMethod=InGame\r\n").encode())

    result = _run("Doom", "Doom II", "--set", "FadeTitle=", "--apply")

    assert result.exit_code == 0, result.output
    assert "FadeTitle: ahk_class X → (taken out)" in _flat(result.output)
    assert ini.read_bytes() == (
        "[Doom II]\r\nApplication=" + GZDOOM + "\r\n; keep me\r\nExitMethod=InGame\r\n").encode()


def test_setting_application_also_sets_working_folder(cab):
    ini = _per_game(cab, "Doom II", (
        "[Doom II]\r\nApplication=" + GZDOOM + "\r\nWorkingFolder=C:\\Ports\\gzdoom\r\n"
        "Parameters=-iwad DOOM2.WAD\r\n").encode())

    result = _run("Doom", "Doom II", "--set", "Application=" + UZDOOM, "--apply")

    assert result.exit_code == 0, result.output
    assert ini.read_bytes() == (
        "[Doom II]\r\nApplication=" + UZDOOM + "\r\nWorkingFolder=C:\\Ports\\uzdoom\r\n"
        "Parameters=-iwad DOOM2.WAD\r\n").encode()


def test_working_folder_given_with_application_is_kept(cab):
    ini = _per_game(cab, "Doom II", b"[Doom II]\r\n")

    result = _run("Doom", "Doom II", "--apply", "--set", "Application=" + UZDOOM,
                  "--set", "WorkingFolder=C:\\Ports\\other")

    assert result.exit_code == 0, result.output
    assert ini.read_bytes() == (
        "[Doom II]\r\nApplication=" + UZDOOM + "\r\nWorkingFolder=C:\\Ports\\other\r\n").encode()
    assert "WorkingFolder doesn't hold uzdoom.exe" in _flat(result.output)


def test_steam_link_gets_no_working_folder(cab):
    ini = _per_game(cab, "Doom II", b"[Doom II]\r\n")

    result = _run("Doom", "Doom II", "--set", "Application=steam://rungameid/2300", "--apply")

    assert result.exit_code == 0, result.output
    assert ini.read_bytes() == b"[Doom II]\r\nApplication=steam://rungameid/2300\r\n"


@pytest.mark.parametrize("encode", [
    pytest.param(lambda t: b"\xef\xbb\xbf" + t.encode("utf-8"), id="utf-8-bom"),
    pytest.param(lambda t: t.encode("cp1252"), id="cp1252"),
    pytest.param(lambda t: ("\ufeff" + t).encode("utf-16-le"), id="utf-16-le"),
    pytest.param(lambda t: t.replace("\r\n", "\n").encode("utf-8"), id="lf"),
])
def test_encoding_bom_and_newlines_are_kept(cab, encode):
    before = ("[Doom II]\r\nApplication=" + GZDOOM + "\r\nFadeTitle=Café ahk_class X\r\n"
              "\r\n[Heretic]\r\nParameters=-iwad HERETIC.WAD\r\n")
    after = ("[Doom II]\r\nApplication=" + GZDOOM + "\r\nFadeTitle=Café ahk_class X\r\n"
             "ExitMethod=Send Alt+F4\r\n\r\n[Heretic]\r\nParameters=-iwad HERETIC.WAD\r\n")
    system_ini = cab["pc"] / "Doom.ini"
    system_ini.write_bytes(encode(before))

    result = _run("Doom", "Doom II", "--set", "ExitMethod=send alt+f4", "--apply")

    assert result.exit_code == 0, result.output
    assert system_ini.read_bytes() == encode(after)


def test_last_line_without_newline_gets_one_before_the_new_key(cab):
    ini = _per_game(cab, "Doom II", b"[Doom II]\r\nApplication=x.exe")

    assert _run("Doom", "Doom II", "--set", "Parameters=-x", "--apply").exit_code == 0

    assert ini.read_bytes() == b"[Doom II]\r\nApplication=x.exe\r\nParameters=-x\r\n"


def test_cp1252_ini_refuses_a_value_it_cannot_hold(cab):
    data = "[Doom II]\r\nFadeTitle=Café\r\n".encode("cp1252")
    ini = _per_game(cab, "Doom II", data)

    result = _run("Doom", "Doom II", "--set", "Parameters=-file ★.wad", "--apply")

    assert result.exit_code == 1
    assert "can't hold these values" in _flat(result.output)
    assert ini.read_bytes() == data


# ── which INI and section ────────────────────────────────────────────────────

def test_wheel_game_without_an_ini_gets_a_new_per_game_ini(cab):
    result = _run("Doom", "Final Doom", "--set", "Parameters=-iwad TNT.WAD", "--apply")

    assert result.exit_code == 0, result.output
    assert (cab["pc"] / "Doom" / "Final Doom.ini").read_bytes() == (
        b"[Final Doom]\r\nParameters=-iwad TNT.WAD\r\n")
    assert "no Application (or SteamID)" in _flat(result.output)


def test_per_game_ini_wins_over_the_system_ini(cab):
    (cab["pc"] / "Doom.ini").write_bytes(b"[Heretic]\r\nParameters=-a\r\n")
    ini = _per_game(cab, "Heretic", b"[Heretic]\r\nParameters=-b\r\n")

    assert _run("Doom", "Heretic", "--set", "Parameters=-c", "--apply").exit_code == 0

    assert ini.read_bytes() == b"[Heretic]\r\nParameters=-c\r\n"
    assert (cab["pc"] / "Doom.ini").read_bytes() == b"[Heretic]\r\nParameters=-a\r\n"


def test_system_ini_without_the_section_gets_it_at_the_end(cab):
    system_ini = cab["pc"] / "Doom.ini"
    system_ini.write_bytes(b"[Heretic]\r\nParameters=-a\r\n")

    assert _run("Doom", "doom ii", "--set", "Parameters=-b", "--apply").exit_code == 0

    assert system_ini.read_bytes() == (
        b"[Heretic]\r\nParameters=-a\r\n\r\n[Doom II]\r\nParameters=-b\r\n")


@pytest.mark.parametrize("typed", ["Hexen: Beyond Heretic", "Hexen Beyond Heretic"])
def test_colon_name_uses_the_database_name_and_a_safe_file_name(cab, typed):
    result = _run("Doom", typed, "--set", "Parameters=-iwad HEXEN.WAD", "--apply")

    assert result.exit_code == 0, result.output
    assert (cab["pc"] / "Doom" / "Hexen Beyond Heretic.ini").read_bytes() == (
        b"[Hexen: Beyond Heretic]\r\nParameters=-iwad HEXEN.WAD\r\n")


def test_game_in_an_ini_but_not_on_the_wheel_is_changed(cab):
    system_ini = cab["pc"] / "Doom.ini"
    system_ini.write_bytes(b"[Strife]\r\nApplication=x.exe\r\n")

    result = _run("Doom", "Strife", "--set", "Parameters=-iwad STRIFE1.WAD", "--apply")

    assert result.exit_code == 0, result.output
    assert system_ini.read_bytes() == b"[Strife]\r\nApplication=x.exe\r\nParameters=-iwad STRIFE1.WAD\r\n"


def test_game_neither_on_the_wheel_nor_in_an_ini_is_skipped(cab):
    result = _run("Doom", "Chex Quest", "--set", "Parameters=-x", "--apply")

    assert result.exit_code == 1
    out = _flat(result.output)
    assert "Chex Quest: skipped, it isn't on the Doom wheel" in out
    assert "0 game(s) changed in 0 INI file(s), 0 already as asked, 1 skipped." in out
    assert list((cab["pc"] / "Doom").iterdir()) == []


# ── refusals ─────────────────────────────────────────────────────────────────

def test_unknown_key_is_refused_with_a_hint(cab):
    ini = _per_game(cab, "Doom II", b"[Doom II]\r\n")

    result = _run("Doom", "Doom II", "--set", "Paramters=-x", "--apply")

    assert result.exit_code == 1
    assert "isn't a PCLauncher key (did you mean Parameters?)" in _flat(result.output)
    assert ini.read_bytes() == b"[Doom II]\r\n"


def test_unknown_exit_method_is_refused(cab):
    ini = _per_game(cab, "Doom II", b"[Doom II]\r\n")

    result = _run("Doom", "Doom II", "--set", "ExitMethod=Kill it", "--apply")

    assert result.exit_code == 1
    assert "ExitMethod 'Kill it' isn't one PCLauncher knows" in _flat(result.output)
    assert ini.read_bytes() == b"[Doom II]\r\n"


@pytest.mark.parametrize("args, message", [
    (["Doom", "Doom II"], "Give GAME and at least one --set"),
    (["Doom", "--set", "Parameters=-x"], "Give GAME and at least one --set"),
    (["Doom", "Doom II", "--set", "Parameters=-x", "--from-csv", "{csv}"],
     "Use either --from-csv, or GAME with --set, not both."),
])
def test_usage_errors(cab, args, message):
    csv = cab["tmp"] / "keys.csv"
    csv.write_text("game,Parameters\nDoom II,-x\n", encoding="utf-8")

    result = _run(*[a.replace("{csv}", str(csv)) for a in args])

    assert result.exit_code == 2
    assert message in _flat(result.output)
    assert list((cab["pc"] / "Doom").iterdir()) == []


def test_set_without_equals_sign_is_refused(cab):
    result = _run("Doom", "Doom II", "--set", "Parameters")

    assert result.exit_code == 1
    assert "write it as KEY=VALUE" in _flat(result.output)


# ── warnings ─────────────────────────────────────────────────────────────────

def test_exit_method_that_needs_another_key_warns(cab):
    _per_game(cab, "Doom II", ("[Doom II]\r\nApplication=" + GZDOOM + "\r\n").encode())

    out = _flat(_run("Doom", "Doom II", "--set", "ExitMethod=WinClose AppWaitExe").output)
    assert "ExitMethod WinClose AppWaitExe needs AppWaitExe" in out

    out = _flat(_run("Doom", "Doom II", "--set", "ExitMethod=WinClose Application").output)
    assert "ExitMethod WinClose Application needs FadeTitle" in out

    out = _flat(_run("Doom", "Doom II", "--set", "ExitMethod=WinClose AppWaitExe",
                     "--set", "AppWaitExe=gzdoom.exe").output)
    assert "needs AppWaitExe" not in out


# ── --from-csv ───────────────────────────────────────────────────────────────

def test_from_csv_sets_each_game_and_empty_cells_leave_keys_alone(cab):
    system_ini = cab["pc"] / "Doom.ini"
    system_ini.write_bytes(
        b"[Doom II]\r\nApplication=x.exe\r\nParameters=-old\r\n\r\n"
        b"[Heretic]\r\nApplication=x.exe\r\nParameters=-iwad HERETIC.WAD\r\n")
    csv = cab["tmp"] / "doom.csv"
    csv.write_bytes(
        "\ufeffGame,parameters,ExitMethod\r\n"
        "Doom II,-iwad DOOM2.WAD,process close application\r\n"
        "Heretic,,InGame\r\n"
        "Chex Quest,-iwad CHEX.WAD,\r\n"
        ",,\r\n".encode("utf-8"))

    result = _run("Doom", "--from-csv", str(csv), "--apply")

    assert result.exit_code == 1               # Chex Quest was skipped
    assert system_ini.read_bytes() == (
        b"[Doom II]\r\nApplication=x.exe\r\nParameters=-iwad DOOM2.WAD\r\n"
        b"ExitMethod=Process Close Application\r\n\r\n"
        b"[Heretic]\r\nApplication=x.exe\r\nParameters=-iwad HERETIC.WAD\r\nExitMethod=InGame\r\n")
    assert "2 game(s) changed in 1 INI file(s), 0 already as asked, 1 skipped." in _flat(result.output)
    assert len(_baks(cab["pc"])) == 1          # one backup per file, not per game


def test_from_csv_with_an_unknown_column_writes_nothing(cab):
    ini = _per_game(cab, "Doom II", b"[Doom II]\r\n")
    csv = cab["tmp"] / "doom.csv"
    csv.write_text("game,Parameters,Speed\nDoom II,-x,fast\n", encoding="utf-8")

    result = _run("Doom", "--from-csv", str(csv), "--apply")

    assert result.exit_code == 1
    assert "column 'Speed' isn't a PCLauncher key" in _flat(result.output)
    assert ini.read_bytes() == b"[Doom II]\r\n"


@pytest.mark.parametrize("header, message", [
    ("game", "the first line names no PCLauncher key beside 'game'"),
    ("name,Parameters", "the first line has no 'game' column"),
])
def test_from_csv_without_game_or_key_columns_is_refused(cab, header, message):
    csv = cab["tmp"] / "doom.csv"
    csv.write_text(header + "\nDoom II\n", encoding="utf-8")

    result = _run("Doom", "--from-csv", str(csv), "--apply")

    assert result.exit_code == 1
    assert message in _flat(result.output)
    assert list((cab["pc"] / "Doom").iterdir()) == []


def test_from_csv_bad_exit_method_writes_nothing(cab):
    ini = _per_game(cab, "Doom II", b"[Doom II]\r\n")
    csv = cab["tmp"] / "doom.csv"
    csv.write_text("game;ExitMethod\nDoom II;Alt+F4\n", encoding="utf-8")

    result = _run("Doom", "--from-csv", str(csv), "--apply")

    assert result.exit_code == 1
    assert "doom.csv line 2: ExitMethod 'Alt+F4' isn't one PCLauncher knows" in _flat(result.output)
    assert ini.read_bytes() == b"[Doom II]\r\n"


# ── --output-dir ─────────────────────────────────────────────────────────────

def test_output_dir_stages_a_copy_and_builds_on_it(cab):
    data = b"[Doom II]\r\nApplication=x.exe\r\n"
    live = _per_game(cab, "Doom II", data)
    stage = cab["tmp"] / "stage"
    staged = stage / "Modules" / "PCLauncher" / "Doom" / "Doom II.ini"

    first = _run("Doom", "Doom II", "--set", "Parameters=-a", "--output-dir", str(stage), "--apply")
    assert first.exit_code == 0, first.output
    assert staged.read_bytes() == b"[Doom II]\r\nApplication=x.exe\r\nParameters=-a\r\n"
    assert "The live INIs are unchanged" in _flat(first.output)

    second = _run("Doom", "Doom II", "--set", "ExitMethod=InGame",
                  "--output-dir", str(stage), "--apply")
    assert second.exit_code == 0, second.output
    assert staged.read_bytes() == (
        b"[Doom II]\r\nApplication=x.exe\r\nParameters=-a\r\nExitMethod=InGame\r\n")
    assert live.read_bytes() == data
    assert _baks(live.parent) == []


def test_output_dir_dry_run_writes_nothing(cab):
    _per_game(cab, "Doom II", b"[Doom II]\r\n")
    stage = cab["tmp"] / "stage"

    result = _run("Doom", "Doom II", "--set", "Parameters=-a", "--output-dir", str(stage))

    assert result.exit_code == 0, result.output
    assert not stage.exists()


# ── helpers ──────────────────────────────────────────────────────────────────
# Imported in each test, so on a version without them only these fail.

def test_key_and_exit_method_spelling():
    from spindoctor.rocketlauncher import pclauncher_exit_method, pclauncher_key

    assert pclauncher_key(" workingfolder ") == "WorkingFolder"
    assert pclauncher_key("DXWNDGAME") == "DXWndGame"
    assert pclauncher_key("Rom_Path") is None
    assert pclauncher_exit_method("winclose  appwaitexe") == "WinClose AppWaitExe"
    assert pclauncher_exit_method("Process Close") is None


def test_set_keys_leaves_other_sections_comments_and_blank_lines():
    from spindoctor.rocketlauncher import read_pclauncher_section, set_pclauncher_keys

    text = ("[heretic]\nParameters=-a\n\n"
            "[Doom II] ; main game\n; comment\nparameters  =  -old  \n\n\n"
            "[Hexen]\nParameters=-c\n")

    new, changes = set_pclauncher_keys(
        text, "Doom II", {"Parameters": "-new", "FadeTitle": "ahk_exe gzdoom.exe"})

    assert new == ("[heretic]\nParameters=-a\n\n"
                   "[Doom II] ; main game\n; comment\nparameters  =  -new\n"
                   "FadeTitle=ahk_exe gzdoom.exe\n\n\n"
                   "[Hexen]\nParameters=-c\n")
    assert changes == [("Parameters", "-old", "-new"), ("FadeTitle", None, "ahk_exe gzdoom.exe")]
    assert read_pclauncher_section(new, "doom ii") == {
        "parameters": "-new", "fadetitle": "ahk_exe gzdoom.exe"}
    assert read_pclauncher_section(new, "Strife") is None


def test_set_keys_reads_and_changes_only_the_first_section_of_a_name():
    from spindoctor.rocketlauncher import read_pclauncher_section, set_pclauncher_keys

    text = "[Doom II]\r\nParameters=-a\r\n[Doom II]\r\nParameters=-b\r\n"

    new, _ = set_pclauncher_keys(text, "Doom II", {"Parameters": "-c"})

    assert new == "[Doom II]\r\nParameters=-c\r\n[Doom II]\r\nParameters=-b\r\n"
    assert read_pclauncher_section(text, "Doom II") == {"parameters": "-a"}


def test_set_keys_taking_out_a_missing_key_changes_nothing():
    from spindoctor.rocketlauncher import set_pclauncher_keys

    text = "[Doom II]\r\nParameters=-a\r\n"

    assert set_pclauncher_keys(text, "Doom II", {"FadeTitle": None}) == (text, [])
    assert set_pclauncher_keys(text, "Heretic", {"FadeTitle": None}) == (text, [])
