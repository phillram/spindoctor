"""RocketLauncher.ini damage, its good copy, and statistics on shortcut wheels."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from spindoctor import cli as cli_module
from spindoctor import favorites, health, rl_settings, wheel_start
from spindoctor.config import Config
from spindoctor.rocketlauncher import turn_off_wheel_statistics

GOOD = (
    "[Settings]\r\nModules_Path=.\\Modules\r\nLast_Rom=Game [b1]\r\n"
    "Default_Front_End_Path=..\\HyperSpin.exe\r\nDefault_Plugin=HyperSpin\r\n\r\n"
    "[Logging]\r\nLogging_Level=3\r\n\r\n[7z]\r\n7z_Path=.\\Module Extensions\\7z.exe\r\n"
)
# What a real cabinet's file looked like: statistics run into [Settings], and
# the [Settings] RocketLauncher then added with its defaults.
DAMAGED = (
    "[General]\r\nTotal_Global_Played_Time=\r\n\r\n[Last_Played_Games]\r\n1_System=Most Played\r\n\r\n"
    "[Top_Ten_Average_Time_Played]\r\n10_Time_Played=33" + GOOD
    + "\r\n[Settings]\r\nDefault_Plugin=RocketLauncherUI\r\n"
)


@pytest.fixture
def cabinet(tmp_path, monkeypatch):
    monkeypatch.setattr(rl_settings, "COPIES_DIR", tmp_path / "copies")
    monkeypatch.setattr(wheel_start, "hyperspin_running", lambda: False)
    rl = tmp_path / "RocketLauncher"
    (rl / "Settings").mkdir(parents=True)
    (rl / "Module Extensions").mkdir()
    (rl / "Module Extensions" / "7z.exe").write_bytes(b"MZ")
    hs = tmp_path / "HyperSpin"
    (hs / "Databases").mkdir(parents=True)
    config = Config(rocketlauncher_dir=str(rl), hyperspin_dir=str(hs))
    ini = rl_settings.settings_path(rl)
    ini.write_bytes(GOOD.encode())
    monkeypatch.setattr(cli_module, "_cfg", lambda: config)
    return SimpleNamespace(config=config, rl=rl, ini=ini, copy=rl_settings.good_copy_path(rl))


def _run(*args):
    return CliRunner().invoke(cli_module.cli, ["rl-settings", *args])


def _child(config, name):
    children = health.check_rocketlauncher_settings(config).children
    return next((c for c in children if c.name == name), None)


# ─── finding damage ──────────────────────────────────────────────────────────


def test_a_file_in_order_has_no_problems():
    assert not rl_settings.find_problems(GOOD, hyperspin=True)


def test_statistics_run_into_the_settings_are_found():
    problems = rl_settings.find_problems(DAMAGED, hyperspin=True)
    text = " ".join(problems.damage)
    assert "[Settings] is run into the line before it" in text
    assert "play statistics" in text
    assert "RocketLauncherUI" in problems.front_end


@pytest.mark.parametrize("text, expected", [
    ("", "no [Settings] section"),
    (GOOD + "[settings]\nDefault_Plugin=HyperSpin\n", "there twice"),
    (GOOD.split("[7z]")[0], "missing that the good copy has: [7z]"),
])
def test_other_damage(text, expected):
    problems = rl_settings.find_problems(text, hyperspin=True, good_text=GOOD)
    assert expected in " ".join(problems.damage)


def test_rocketlauncherui_is_fine_without_hyperspin():
    text = GOOD.replace("Default_Plugin=HyperSpin", "Default_Plugin=RocketLauncherUI")
    assert not rl_settings.find_problems(text, hyperspin=False)
    problems = rl_settings.find_problems(text, hyperspin=True)
    assert problems.front_end and not problems.damage


# ─── the good copy ───────────────────────────────────────────────────────────


def test_a_damaged_file_never_replaces_the_good_copy(cabinet):
    assert not rl_settings.keep_good_copy(cabinet.config)
    cabinet.ini.write_bytes(DAMAGED.encode())
    assert rl_settings.keep_good_copy(cabinet.config)
    assert cabinet.copy.read_bytes() == GOOD.encode()


def test_each_rocketlauncher_folder_has_its_own_copy(tmp_path):
    assert rl_settings.good_copy_path(tmp_path / "a") != rl_settings.good_copy_path(tmp_path / "b")


def test_restore_previews_then_writes_and_keeps_the_damaged_file(cabinet):
    rl_settings.keep_good_copy(cabinet.config)
    cabinet.ini.write_bytes(DAMAGED.encode())

    assert _run().exit_code == 1
    preview = _run("--restore")
    assert preview.exit_code == 0 and "Dry run" in preview.output
    assert cabinet.ini.read_bytes() == DAMAGED.encode()

    applied = _run("--restore", "--apply")
    assert applied.exit_code == 0, applied.output
    assert cabinet.ini.read_bytes() == GOOD.encode()
    kept = list(cabinet.copy.parent.glob("RocketLauncher.replaced-*.ini"))
    assert [p.read_bytes() for p in kept] == [DAMAGED.encode()]
    # Nothing new is left in RocketLauncher's own folder.
    assert [p.name for p in cabinet.ini.parent.iterdir()] == ["RocketLauncher.ini"]


def test_restore_brings_back_a_deleted_file(cabinet):
    rl_settings.keep_good_copy(cabinet.config)
    cabinet.ini.unlink()
    assert _run("--restore", "--apply").exit_code == 0
    assert cabinet.ini.read_bytes() == GOOD.encode()


def test_restore_refuses_while_hyperspin_runs(cabinet, monkeypatch):
    rl_settings.keep_good_copy(cabinet.config)
    cabinet.ini.write_bytes(DAMAGED.encode())
    monkeypatch.setattr(wheel_start, "hyperspin_running", lambda: True)
    assert _run("--restore", "--apply").exit_code == 1
    assert cabinet.ini.read_bytes() == DAMAGED.encode()


def test_restore_without_a_good_copy_changes_nothing(cabinet):
    cabinet.ini.write_bytes(DAMAGED.encode())
    assert _run("--restore", "--apply").exit_code == 1
    assert cabinet.ini.read_bytes() == DAMAGED.encode()


def test_a_file_in_order_is_not_restored_over(cabinet):
    rl_settings.keep_good_copy(cabinet.config)
    newer = GOOD.replace("Game [b1]", "Another Game").encode()
    cabinet.ini.write_bytes(newer)
    result = _run("--restore", "--apply")
    assert result.exit_code == 0 and "Nothing to restore" in result.output
    assert cabinet.ini.read_bytes() == newer
    # Nor is it a failure when there is no copy yet: nothing is wrong.
    rl_settings.good_copy_path(cabinet.config.rocketlauncher_dir).unlink()
    result = _run("--restore")
    assert result.exit_code == 0 and "Nothing to restore" in result.output


# ─── statistics on shortcut wheels ───────────────────────────────────────────


def test_only_the_statistics_key_changes(cabinet):
    path = cabinet.rl / "Settings" / "Favorites" / "RocketLauncher.ini"
    path.parent.mkdir()
    before = "[Fade]\r\nFade_In=caf\xe9\r\n\r\n[Statistics]\r\nStatistics_Enabled=use_global\r\n\r\n[Z]\r\na=1\r\n"
    path.write_bytes(before.encode("cp1252"))
    assert turn_off_wheel_statistics("Favorites", cabinet.rl) == path
    assert path.read_bytes() == before.replace("use_global", "false").encode("cp1252")
    assert turn_off_wheel_statistics("Favorites", cabinet.rl) is None


def test_a_wheel_without_its_own_settings_gets_them(cabinet):
    path = turn_off_wheel_statistics("Most Played", cabinet.rl)
    assert path.read_bytes() == b"[Statistics]\r\nStatistics_Enabled=false\r\n"


def test_rebuilding_a_wheel_turns_statistics_off_and_saves_a_good_copy(cabinet):
    system = cabinet.config.databases_dir / "NES"
    system.mkdir()
    (system / "NES.xml").write_text(
        '<menu><game name="Contra"><description>Contra</description></game></menu>', encoding="utf-8")
    store = favorites.FavoriteStore()
    favorites.add(store, "NES", "Contra")
    favorites.rebuild(store, cabinet.config, skip_media=True)
    wheel = cabinet.rl / "Settings" / store.target_system / "RocketLauncher.ini"
    assert "Statistics_Enabled=false" in wheel.read_text()
    assert cabinet.copy.read_bytes() == GOOD.encode()


# ─── doctor ──────────────────────────────────────────────────────────────────


def test_doctor_fails_on_damage_and_names_the_restore(cabinet):
    assert _child(cabinet.config, "Settings file").status == health.Status.OK
    cabinet.ini.write_bytes(DAMAGED.encode())
    assert "backup" in _child(cabinet.config, "Settings file").fix
    cabinet.copy.parent.mkdir(parents=True)
    cabinet.copy.write_bytes(GOOD.encode())
    found = _child(cabinet.config, "Settings file")
    assert found.status == health.Status.FAIL
    assert "rl-settings --restore --apply" in found.fix


@pytest.mark.parametrize("own, global_value, on", [
    ("use_global", "true", True),
    ("use_global", "false", False),
    ("true", "false", True),
    ("false", "true", False),
    (None, None, True),         # counted as on when nothing says otherwise
])
def test_doctor_reports_shortcut_wheels_that_save_statistics(cabinet, own, global_value, on):
    settings = cabinet.rl / "Settings"
    assert _child(cabinet.config, "Shortcut wheel statistics") is None
    (settings / "Favorites").mkdir()
    (settings / "NES").mkdir()      # an ordinary wheel may save them
    if own:
        (settings / "Favorites" / "RocketLauncher.ini").write_text(f"[Statistics]\nStatistics_Enabled={own}\n")
        (settings / "Global RocketLauncher.ini").write_text(
            f"[Statistics]\nStatistics_Enabled={global_value}\n")
    found = _child(cabinet.config, "Shortcut wheel statistics")
    assert found.status == (health.Status.WARN if on else health.Status.OK)
    assert "NES" not in found.detail
