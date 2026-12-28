"""Shortcut wheels start games with one RocketLauncher where it is safe.

RocketLauncher switches to another system for a game whose section in the
wheel's ``Games.ini`` has ``System=``.  On a real cabinet that replaced the
second RocketLauncher PCLauncher used to run: MAME started directly, the play
counted under MAME and HyperSpin came back.  These tests hold the rules read
from RocketLauncher 1.2.0.1's own script.
"""
from __future__ import annotations

import pytest

from spindoctor import one_launch, recent
from spindoctor.config import Config
from spindoctor.medialink import LinkMode
from spindoctor.one_launch import (
    BEGIN, END, Override, parse_overrides, remove_one_launch_sections, write_one_launch_sections,
)

WHEEL = "Most Played"


def _write(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def _system(rl, name, games_ini=None, emulator="MAME"):
    _write(rl / "Settings" / name / "Emulators.ini", f"[ROMS]\nDefault_Emulator={emulator}\n")
    if games_ini is not None:
        _write(rl / "Settings" / name / "Games.ini", games_ini)


def _games_ini(rl):
    return rl / "Settings" / WHEEL / "Games.ini"


def _sections(rl):
    return parse_overrides(_games_ini(rl).read_text(encoding="utf-8"))


@pytest.fixture
def rl(tmp_path):
    _system(tmp_path, "MAME")
    return tmp_path


# ─── which games switch ──────────────────────────────────────────────────────

def test_a_plain_game_switches_to_its_system(rl):
    result = write_one_launch_sections(WHEEL, [("galaga", "MAME", "galaga")], rl)
    assert (result.one, result.two) == (1, 0)
    assert _sections(rl) == {"galaga": Override("", "MAME")}


def test_the_source_wheels_emulator_is_copied(rl):
    # RocketLauncher doesn't read MAME's Games.ini after the switch.
    _system(rl, "MAME", "[simpsons]\nEmulator=MAME (MultiPlayer)\nSystem=\n")
    write_one_launch_sections(WHEEL, [("simpsons", "MAME", "simpsons")], rl)
    assert _sections(rl) == {"simpsons": Override("MAME (MultiPlayer)", "MAME")}


def test_the_source_wheels_own_system_is_followed_once(rl):
    _system(rl, "Driving Games", "[daytona]\nEmulator=Model 2 (Driving)\nSystem=Sega Model 2\n")
    # Not followed: RocketLauncher reads one Games.ini per launch.
    _system(rl, "Sega Model 2", "[daytona]\nEmulator=Other\nSystem=MAME\n")
    write_one_launch_sections(WHEEL, [("daytona", "Driving Games", "daytona")], rl)
    assert _sections(rl) == {"daytona": Override("Model 2 (Driving)", "Sega Model 2")}


@pytest.mark.parametrize("name,system,rom", [
    ("Tetris (MAME)", "MAME", "Tetris"),        # renamed: two systems share the name
    ("Sonic [!]", "MAME", "Sonic [!]"),         # RocketLauncher reads [Sonic [!]
    ("1+1=2", "MAME", "1+1=2"),                 # a line with = is never a header
    ("Pokémon", "MAME", "Pokémon"),
    ("doom", "No Settings", "doom"),
])
def test_games_that_cannot_switch_keep_two_launches(rl, name, system, rom):
    result = write_one_launch_sections(WHEEL, [(name, system, rom)], rl)
    assert (result.one, result.two) == (0, 1)
    assert not _games_ini(rl).exists()


@pytest.mark.parametrize("name", ["Ghosts 'n Goblins (USA) & Co.", "Armor..Attack (World)", "a;b", "x [y"])
def test_punctuation_rocketlauncher_can_read(rl, name):
    write_one_launch_sections(WHEEL, [(name, "MAME", name)], rl)
    assert _sections(rl) == {name.lower(): Override("", "MAME")}


# ─── the user's own sections ─────────────────────────────────────────────────

def test_the_users_text_stays_and_wins(rl):
    own = "# mine\r\n[pacman]\r\nSystem=\r\n[galaga]\r\nEmulator=Mine\r\nSystem=MAME"
    _write(_games_ini(rl), own)
    entries = [(g, "MAME", g) for g in ("pacman", "galaga", "dkong")]
    result = write_one_launch_sections(WHEEL, entries, rl)
    assert (result.one, result.two, result.warnings) == (2, 1, ())
    data = _games_ini(rl).read_bytes().decode()
    assert data.startswith(own + "\r\n")
    assert "\n" not in data.replace("\r\n", "")
    assert _sections(rl) == {
        "pacman": Override(), "galaga": Override("Mine", "MAME"), "dkong": Override("", "MAME"),
    }


def test_a_users_section_for_another_system_is_reported(rl):
    _write(_games_ini(rl), "[galaga]\nSystem=HBMAME\n")
    result = write_one_launch_sections(WHEEL, [("galaga", "MAME", "galaga")], rl)
    assert len(result.warnings) == 1 and "HBMAME" in result.warnings[0]


def test_rebuilds_replace_only_our_sections(rl):
    _write(_games_ini(rl), "[mine]\nSystem=MAME\n")
    write_one_launch_sections(WHEEL, [("galaga", "MAME", "galaga")], rl)
    after = _games_ini(rl).read_text(encoding="utf-8") + "[later]\nSystem=MAME\n"
    _write(_games_ini(rl), after)
    write_one_launch_sections(WHEEL, [("dkong", "MAME", "dkong")], rl)
    assert set(_sections(rl)) == {"mine", "later", "dkong"}
    assert _games_ini(rl).read_text(encoding="utf-8").count(BEGIN) == 1


def test_an_unchanged_wheel_is_not_rewritten(rl, monkeypatch):
    entries = [("galaga", "MAME", "galaga")]
    write_one_launch_sections(WHEEL, entries, rl)
    monkeypatch.setattr(one_launch, "write_windows_text", lambda *a: pytest.fail("rewritten"))
    write_one_launch_sections(WHEEL, entries, rl)


def test_removing_gives_the_users_file_back(rl):
    own = "; note\n\n[mine]\nSystem=MAME\n"
    _write(_games_ini(rl), own)
    write_one_launch_sections(WHEEL, [("galaga", "MAME", "galaga")], rl)
    assert remove_one_launch_sections(WHEEL, rl)
    assert _games_ini(rl).read_bytes().decode() == own
    assert not remove_one_launch_sections(WHEEL, rl)


@pytest.mark.parametrize("damaged", [
    f"{BEGIN}\n[old]\nSystem=MAME\n[mine]\nSystem=MAME\n",
    f"[mine]\nSystem=MAME\n{END}\n[old]\nSystem=MAME\n",
])
def test_a_lost_marker_never_takes_sections_along(rl, damaged):
    _write(_games_ini(rl), damaged)
    for game in ("galaga", "dkong"):
        write_one_launch_sections(WHEEL, [(game, "MAME", game)], rl)
    assert set(_sections(rl)) == {"old", "mine", "dkong"}


# ─── parsing as RocketLauncher does ──────────────────────────────────────────

def test_parse_overrides_follows_rocketlauncher():
    text = ("Emulator=before any section\n[A]\n; Was: Emulator=Old\nEmulator= One ; note\n"
            "[a]\nSystem=ignored: the section repeats\n[B] ; note\nemulator=\nSystem=S\nSystem=T\n"
            "<!--Paste Output Below Here-->\n")
    assert parse_overrides(text) == {"a": Override("One", ""), "b": Override("", "S")}


# ─── through a wheel rebuild ─────────────────────────────────────────────────

@pytest.fixture
def cabinet(tmp_path):
    hs, rl = tmp_path / "hs", tmp_path / "rl"
    for system, emulator in (("MAME", "MAME"), ("PC Games", "PCLauncher")):
        games = ["shared", f"only {system}"]
        _write(hs / "Databases" / system / f"{system}.xml",
               "<menu>" + "".join(f'<game name="{g}"><description>{g}</description></game>'
                                  for g in games) + "</menu>")
        _write(rl / "Data" / "Statistics" / f"{system}.ini",
               "".join(f"[{g}]\nNumber_of_Times_Played=3\nTotal_Time_Played=600\n"
                       "Last_Time_Played=2026-04-27 18:33:12\n" for g in games))
        _system(rl, system, emulator=emulator)
    return Config(hyperspin_dir=str(hs), rocketlauncher_dir=str(rl))


def test_a_rebuild_writes_sections_and_keeps_pclauncher_files(config_home, cabinet, tmp_path, capsys):
    recent.rebuild(cabinet, target_system=WHEEL, media_mode=LinkMode.COPY)
    rl = tmp_path / "rl"
    assert _sections(rl) == {
        "only mame": Override("", "MAME"), "only pc games": Override("", "PC Games"),
    }
    assert "2 game(s) start with one RocketLauncher, 2 with two" in capsys.readouterr().out
    module = (rl / "Modules" / "PCLauncher" / f"{WHEEL}.ini").read_text(encoding="utf-8")
    for name in ("only MAME", "only PC Games", "shared (MAME)", "shared (PC Games)"):
        assert f"[{name}]" in module
    # Clearing the wheel takes the sections out again; a preview doesn't.
    recent.clear_wheel_artifacts(cabinet, WHEEL, dry_run=True)
    assert _sections(rl)
    recent.clear_wheel_artifacts(cabinet, WHEEL, dry_run=False)
    assert _sections(rl) == {}


def test_a_dry_run_writes_no_sections(config_home, cabinet, tmp_path):
    recent.rebuild(cabinet, target_system=WHEEL, dry_run=True)
    assert not _games_ini(tmp_path / "rl").exists()


def test_a_write_error_does_not_fail_the_rebuild(config_home, cabinet, monkeypatch):
    def refuse(*_a):
        raise PermissionError("in use")
    monkeypatch.setattr(one_launch, "write_windows_text", refuse)
    summary = recent.rebuild(cabinet, target_system=WHEEL, media_mode=LinkMode.COPY)
    assert summary.entries == 4
    assert any("one-launch" in e for e in summary.media_errors)
