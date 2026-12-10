"""``ledblinky admin-leds set`` counts the keys it adds apart from those it removes.

``--search-on`` / ``--lmouse-on`` / ``--rmouse-on`` attach a button's key to
the lit Pause control's ``inputCodes``, and the ``-off`` options take it off
again. Both used to go into one counter that the summary always called
"key removed", so turning the click lights on said "2 key removed".
"""
import re

import pytest
from click.testing import CliRunner

from spindoctor import ledblinky as lb
from spindoctor.config import Config

# A gun wheel like a real cabinet's: its DEFAULT and one game's own group,
# Pause lit and carrying Search's "/" beside its own keys.
CONTROLS_XML = """<?xml version="1.0"?>
<dat>
  <emulator emuname="Gun_Games" emuDesc="">
    <controlGroup groupName="DEFAULT" voice="" numPlayers="2" alternating="0" jukebox="0">
      <player number="0">
        <control name="UI_CANCEL" voice="" alwaysActive="1" color="Plum" inputCodes="KEYCODE_ESC" />
        <control name="UI_PAUSE" voice="" alwaysActive="1" color="Amber" inputCodes="KEYCODE_SLASH|KEYCODE_P|KEY_MAMEPAUSE" />
        <control name="UI_SELECT" voice="" alwaysActive="0" color="Green" inputCodes="" />
      </player>
    </controlGroup>
    <controlGroup groupName="area51" voice="Area 51 (R3000)" numPlayers="2" alternating="0" jukebox="0">
      <player number="0">
        <control name="UI_CANCEL" voice="" alwaysActive="1" color="Plum" inputCodes="KEYCODE_ESC" />
        <control name="UI_PAUSE" voice="" alwaysActive="1" color="Amber" inputCodes="KEYCODE_SLASH|KEYCODE_P|KEY_MAMEPAUSE" />
        <control name="UI_SELECT" voice="" alwaysActive="0" color="Green" inputCodes="" />
      </player>
      <player number="1">
        <control name="START1" voice="Start Game" alwaysActive="0" color="White" inputCodes="KEYCODE_R" />
      </player>
    </controlGroup>
  </emulator>
</dat>
"""

# Every admin key has a port, so nothing is reported as unlightable.
INPUT_MAP = """<?xml version="1.0"?>
<LEDBlinkyInputMap>
  <port number="1" label="EXIT" type="R" inputCodes="KEYCODE_ESC"/>
  <port number="2" label="PAUSE" type="R" inputCodes="KEYCODE_P"/>
  <port number="3" label="SEARCH" type="R" inputCodes="KEYCODE_SLASH"/>
  <port number="4" label="LMOUSE" type="R" inputCodes="MOUSECODE_1_BUTTON1"/>
  <port number="5" label="RMOUSE" type="R" inputCodes="MOUSECODE_1_BUTTON2"/>
</LEDBlinkyInputMap>
"""

SCOPE = ["--emulator", "Gun_Games", "--games", "area51"]


@pytest.fixture
def led_dir(tmp_path):
    # open(newline="") writes the text as it is (write_text(newline=) is 3.10+).
    for name, text in (("LEDBlinkyControls.xml", CONTROLS_XML),
                       ("LEDBlinkyInputMap.xml", INPUT_MAP)):
        with (tmp_path / name).open("w", encoding="utf-8", newline="") as fh:
            fh.write(text)
    return tmp_path


@pytest.fixture
def config(led_dir):
    return Config(ledblinky_dir=str(led_dir))


def _xml(led_dir):
    return (led_dir / "LEDBlinkyControls.xml").read_text(encoding="utf-8")


def _pause_codes(led_dir, group):
    block = re.search(rf'<controlGroup groupName="{group}".*?</controlGroup>',
                      _xml(led_dir), re.S).group(0)
    return re.search(r'name="UI_PAUSE"[^>]*inputCodes="([^"]*)"', block).group(1).split("|")


def _set(config, **kw):
    return lb.set_admin_led_controls(config, emulator="Gun_Games", games=["area51"], **kw)


def _cli(monkeypatch, config, args):
    """Run the CLI; ``flat`` is its output with styling and line wrapping removed."""
    from click import unstyle

    from spindoctor.cli import cli
    monkeypatch.setattr("spindoctor.cli.load_config", lambda: config)
    result = CliRunner().invoke(cli, ["ledblinky", "admin-leds"] + args)
    result.flat = " ".join(unstyle(result.output).split())
    return result


# ── the counts ────────────────────────────────────────────────────────────────

def test_on_counts_keys_added(config, led_dir):
    result = _set(config, on_buttons=["lmouse", "rmouse"], dry_run=False, backup=False)
    assert (result.keycodes_added, result.keycodes_removed) == (2, 0)
    assert result.keycode_changes == 2
    assert result.groups_changed == 1
    assert _pause_codes(led_dir, "area51")[-2:] == ["MOUSECODE_1_BUTTON1", "MOUSECODE_1_BUTTON2"]


def test_off_counts_keys_removed(config, led_dir):
    result = _set(config, off_buttons=["search"], dry_run=False, backup=False)
    assert (result.keycodes_added, result.keycodes_removed) == (0, 1)
    assert result.keycode_changes == 1
    assert "KEYCODE_SLASH" not in _pause_codes(led_dir, "area51")
    assert "KEYCODE_SLASH" in _pause_codes(led_dir, "DEFAULT")


def test_on_and_off_together_count_apart(config, led_dir):
    result = _set(config, off_buttons=["search"], on_buttons=["lmouse"],
                  dry_run=False, backup=False)
    assert (result.keycodes_added, result.keycodes_removed) == (1, 1)
    assert result.keycode_changes == 2
    assert _pause_codes(led_dir, "area51") == ["KEYCODE_P", "KEY_MAMEPAUSE", "MOUSECODE_1_BUTTON1"]


def test_dry_run_counts_the_same_and_writes_nothing(config, led_dir):
    result = _set(config, off_buttons=["search"], on_buttons=["lmouse", "rmouse"])
    assert (result.keycodes_added, result.keycodes_removed) == (2, 1)
    assert _xml(led_dir) == CONTROLS_XML


def test_whole_wheel_counts_every_group(config):
    result = lb.set_admin_led_controls(config, off_buttons=["search"], emulator="Gun_Games")
    assert (result.keycodes_added, result.keycodes_removed) == (0, 2)
    assert result.groups_changed == 2


def test_nothing_to_add_or_remove_counts_nothing(config):
    # Search is already on Pause; the click keys are on no lit control.
    result = _set(config, off_buttons=["lmouse"], on_buttons=["search"])
    assert (result.keycodes_added, result.keycodes_removed, result.keycode_changes) == (0, 0, 0)
    assert result.already_dark == ["lmouse"]


# ── the summary line ──────────────────────────────────────────────────────────

def test_cli_on_says_added(monkeypatch, config, led_dir):
    res = _cli(monkeypatch, config, ["set", "--lmouse-on", "--rmouse-on"] + SCOPE)
    assert res.exit_code == 0, res.output
    assert ("would change: 1 control group(s) "
            "(0 alwaysActive + 0 color + 2 key(s) added)") in res.flat
    assert "removed" not in res.flat
    assert _xml(led_dir) == CONTROLS_XML


def test_cli_off_says_removed(monkeypatch, config):
    res = _cli(monkeypatch, config, ["set", "--search-off"] + SCOPE)
    assert res.exit_code == 0, res.output
    assert ("would change: 1 control group(s) "
            "(0 alwaysActive + 0 color + 1 key(s) removed)") in res.flat
    assert "added" not in res.flat


def test_cli_on_and_off_says_both(monkeypatch, config):
    res = _cli(monkeypatch, config, ["set", "--search-off", "--lmouse-on", "--rmouse-on"] + SCOPE)
    assert res.exit_code == 0, res.output
    assert ("would change: 1 control group(s) "
            "(0 alwaysActive + 0 color + 2 key(s) added + 1 key(s) removed)") in res.flat


def test_cli_apply_then_nothing_left(monkeypatch, config, led_dir):
    res = _cli(monkeypatch, config, ["set", "--lmouse-on", "--apply", "--no-backup"] + SCOPE)
    assert res.exit_code == 0, res.output
    assert "changed: 1 control group(s) (0 alwaysActive + 0 color + 1 key(s) added)" in res.flat
    assert "MOUSECODE_1_BUTTON1" in _pause_codes(led_dir, "area51")
    again = _cli(monkeypatch, config, ["set", "--lmouse-on"] + SCOPE)
    assert again.exit_code == 0, again.output
    assert "(0 alwaysActive + 0 color)" in again.flat
    assert "key(s)" not in again.flat
    assert "Nothing to change" in again.flat


def test_cli_color_change_names_no_keys(monkeypatch, config):
    res = _cli(monkeypatch, config, ["set", "--pause", "Red"] + SCOPE)
    assert res.exit_code == 0, res.output
    assert "would change: 1 control group(s) (0 alwaysActive + 1 color)" in res.flat
    assert "key(s)" not in res.flat
