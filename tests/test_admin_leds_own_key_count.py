"""``ledblinky admin-leds set`` counts Exit / Pause / Select's own keys as keys.

Turning one of them off sets ``alwaysActive="0"`` and also takes the control's
own key(s) off its ``inputCodes`` (``alwaysActive="0"`` alone leaves the button
lit); lighting it again puts them back. That key edit used to be counted under
"alwaysActive", so one control turned off in one group said "2 alwaysActive".
"""
import re

import pytest
from click.testing import CliRunner

from spindoctor import ledblinky as lb
from spindoctor.config import Config

# One game's group as on a real cabinet: Exit and Pause lit (Search's "/" rides
# on Pause), Select dark with its key taken off.
CONTROLS_XML = """<?xml version="1.0"?>
<dat>
  <emulator emuname="Gun_Games" emuDesc="">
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

INPUT_MAP = """<?xml version="1.0"?>
<LEDBlinkyInputMap>
  <port number="1" label="EXIT" type="R" inputCodes="KEYCODE_ESC"/>
  <port number="2" label="PAUSE" type="R" inputCodes="KEYCODE_P"/>
  <port number="3" label="SELECT" type="R" inputCodes="KEYCODE_ENTER"/>
  <port number="4" label="SEARCH" type="R" inputCodes="KEYCODE_SLASH"/>
  <port number="5" label="LMOUSE" type="R" inputCodes="MOUSECODE_1_BUTTON1"/>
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


def _control(led_dir, name):
    text = (led_dir / "LEDBlinkyControls.xml").read_text(encoding="utf-8")
    return re.search(rf'<control name="{name}"[^>]*/>', text).group(0)


def _set(config, updates, **kw):
    return lb.set_admin_led_controls(config, updates, emulator="Gun_Games", games=["area51"], **kw)


def _counts(result):
    return (result.active_changes, result.color_changes,
            result.keycodes_added, result.keycodes_removed)


def _cli(monkeypatch, config, args):
    """Run the CLI; ``flat`` is its output with styling and line wrapping removed."""
    from click import unstyle

    from spindoctor.cli import cli
    monkeypatch.setattr("spindoctor.cli.load_config", lambda: config)
    result = CliRunner().invoke(cli, ["ledblinky", "admin-leds", "set"] + args + SCOPE)
    result.flat = " ".join(unstyle(result.output).split())
    return result


# ── the counts ────────────────────────────────────────────────────────────────

def test_exit_off_is_one_flip_and_one_key_removed(config, led_dir):
    result = _set(config, {"exit": "off"}, dry_run=False, backup=False)
    assert _counts(result) == (1, 0, 0, 1)
    assert result.keycode_changes == 1
    assert 'alwaysActive="0"' in _control(led_dir, "UI_CANCEL")
    assert 'inputCodes=""' in _control(led_dir, "UI_CANCEL")


def test_pause_off_counts_both_its_keys(config, led_dir):
    # Pause has two keys of its own; Search's "/" on it is left alone.
    result = _set(config, {"pause": "off"}, dry_run=False, backup=False)
    assert _counts(result) == (1, 0, 0, 2)
    assert 'inputCodes="KEYCODE_SLASH"' in _control(led_dir, "UI_PAUSE")


def test_lighting_dark_select_puts_its_key_back(config, led_dir):
    # Already Green: a flip and a key, no colour change.
    result = _set(config, {"select": "Green"}, dry_run=False, backup=False)
    assert _counts(result) == (1, 0, 1, 0)
    assert 'alwaysActive="1" color="Green" inputCodes="KEYCODE_ENTER"' in _control(led_dir, "UI_SELECT")


def test_pause_off_then_on_again(config, led_dir):
    _set(config, {"pause": "off"}, dry_run=False, backup=False)
    result = _set(config, {"pause": "Red"}, dry_run=False, backup=False)
    assert _counts(result) == (1, 1, 2, 0)
    assert 'inputCodes="KEYCODE_SLASH|KEYCODE_P|KEY_MAMEPAUSE"' in _control(led_dir, "UI_PAUSE")


def test_recolouring_a_lit_control_changes_no_key(config):
    result = _set(config, {"exit": "Red"})
    assert _counts(result) == (0, 1, 0, 0)
    assert result.keycode_changes == 0


def test_own_key_and_click_key_add_up(config):
    # Exit's own key off, the left click's key onto Pause.
    result = _set(config, {"exit": "off"}, on_buttons=["lmouse"])
    assert _counts(result) == (1, 0, 1, 1)
    assert result.keycode_changes == 2


def test_dry_run_counts_the_same_and_writes_nothing(config, led_dir):
    result = _set(config, {"exit": "off", "pause": "off", "select": "Blue"})
    assert _counts(result) == (3, 1, 1, 3)
    assert (led_dir / "LEDBlinkyControls.xml").read_text(encoding="utf-8") == CONTROLS_XML


# ── the summary line ──────────────────────────────────────────────────────────

def test_cli_pause_off(monkeypatch, config):
    res = _cli(monkeypatch, config, ["--pause", "off"])
    assert res.exit_code == 0, res.output
    assert ("would change: 1 control group(s) "
            "(1 alwaysActive + 0 color + 2 key(s) removed)") in res.flat


def test_cli_select_back_on(monkeypatch, config):
    res = _cli(monkeypatch, config, ["--select", "Green"])
    assert res.exit_code == 0, res.output
    assert ("would change: 1 control group(s) "
            "(1 alwaysActive + 0 color + 1 key(s) added)") in res.flat


def test_cli_exit_off_and_click_on(monkeypatch, config):
    res = _cli(monkeypatch, config, ["--exit", "off", "--lmouse-on"])
    assert res.exit_code == 0, res.output
    assert ("would change: 1 control group(s) "
            "(1 alwaysActive + 0 color + 1 key(s) added + 1 key(s) removed)") in res.flat


def test_cli_apply_then_nothing_left(monkeypatch, config, led_dir):
    res = _cli(monkeypatch, config, ["--select", "off", "--apply", "--no-backup"])
    assert res.exit_code == 0, res.output
    # Select is already dark with no key here.
    assert "(0 alwaysActive + 0 color)" in res.flat
    assert "Nothing to change" in res.flat
    assert (led_dir / "LEDBlinkyControls.xml").read_text(encoding="utf-8") == CONTROLS_XML
