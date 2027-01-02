"""``ledblinky admin-leds randomize`` changes colors only: dark buttons stay dark.

A button turned off with ``admin-leds set`` has ``alwaysActive="0"`` and its
own key taken off its ``inputCodes``. ``randomize`` used to set both back
(through the same rewrite ``set`` uses to light a button), so every button
turned off lit again, while its summary said "0 alwaysActive".
"""
import random
import re

import pytest
from click.testing import CliRunner

from spindoctor import ledblinky as lb
from spindoctor.config import Config

# DEFAULT has Select turned off; area51's own group has Exit turned off.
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
        <control name="UI_CANCEL" voice="" alwaysActive="0" color="Plum" inputCodes="" />
        <control name="UI_PAUSE" voice="" alwaysActive="1" color="Amber" inputCodes="KEYCODE_P|KEY_MAMEPAUSE" />
        <control name="UI_SELECT" voice="" alwaysActive="1" color="Green" inputCodes="KEYCODE_ENTER" />
      </player>
    </controlGroup>
  </emulator>
</dat>
"""

PALETTE = ["Red", "Blue", "Yellow", "Cyan", "Purple"]


@pytest.fixture
def led_dir(tmp_path):
    # open(newline="") writes the text as it is (write_text(newline=) is 3.10+).
    with (tmp_path / "LEDBlinkyControls.xml").open("w", encoding="utf-8", newline="") as fh:
        fh.write(CONTROLS_XML)
    (tmp_path / "Color-RGB.ini").write_text(
        "[Colors]\nRed=48,0,0\nBlue=0,0,48\nYellow=48,48,0\nCyan=0,48,48\nPurple=48,0,48\n"
        "Black=0,0,0\nUnlit=0,0,0\n",    # never drawn: a random color has to light
        encoding="utf-8",
    )
    return tmp_path


@pytest.fixture
def config(led_dir):
    return Config(ledblinky_dir=str(led_dir))


def _xml(led_dir):
    return (led_dir / "LEDBlinkyControls.xml").read_text(encoding="utf-8")


def _control(text, group, name):
    block = re.search(rf'<controlGroup groupName="{group}".*?</controlGroup>', text, re.S).group(0)
    return re.search(rf'<control name="{name}"[^>]*/>', block).group(0)


def _without_colors(text):
    return re.sub(r'\bcolor="[^"]*"', 'color=""', text)


def _randomize(config, **kw):
    return lb.randomize_admin_led_controls(config, emulator="Gun_Games", seed=7,
                                           dry_run=False, backup=False, **kw)


def test_dark_buttons_stay_dark(config, led_dir):
    _randomize(config)
    text = _xml(led_dir)
    for group, name in (("DEFAULT", "UI_SELECT"), ("area51", "UI_CANCEL")):
        ctrl = _control(text, group, name)
        assert 'alwaysActive="0"' in ctrl and 'inputCodes=""' in ctrl, ctrl


def test_only_colors_change(config, led_dir):
    _randomize(config)
    text = _xml(led_dir)
    assert text != CONTROLS_XML
    # Every byte but the color values is as it was: flags, keys, layout.
    assert _without_colors(text) == _without_colors(CONTROLS_XML)


def test_colors_are_drawn_as_before(config, led_dir):
    # Dark buttons still draw their color, so a seed gives the lit buttons the
    # colors it gave them before: one draw per button, group by group.
    _randomize(config)
    rng = random.Random(7)
    expected = [rng.choice(PALETTE) for _ in range(6)]
    got = re.findall(r'<control name="UI_(?:CANCEL|PAUSE|SELECT)"[^>]*color="([^"]*)"', _xml(led_dir))
    assert got == expected


def test_summary_counts_colors_only(config):
    result = lb.randomize_admin_led_controls(config, emulator="Gun_Games", seed=7)
    assert result.active_changes == 0
    assert (result.keycodes_added, result.keycodes_removed, result.keycode_changes) == (0, 0, 0)
    old = ["Plum", "Amber", "Green", "Plum", "Amber", "Green"]
    rng = random.Random(7)
    assert result.color_changes == sum(rng.choice(PALETTE) != c for c in old)


def test_one_buttons_colors_only(config, led_dir):
    _randomize(config, buttons=["exit"])
    text = _xml(led_dir)
    assert 'alwaysActive="0"' in _control(text, "area51", "UI_CANCEL")
    assert _control(text, "DEFAULT", "UI_SELECT") == _control(CONTROLS_XML, "DEFAULT", "UI_SELECT")


def test_game_cloned_from_default_keeps_its_dark_select(config, led_dir):
    result = _randomize(config, games=["sinistar"])
    assert result.groups_added == 1
    ctrl = _control(_xml(led_dir), "sinistar", "UI_SELECT")
    assert 'alwaysActive="0"' in ctrl and 'inputCodes=""' in ctrl, ctrl


def test_cli_apply_keeps_dark_buttons(monkeypatch, config, led_dir):
    from click import unstyle

    from spindoctor.cli import cli
    monkeypatch.setattr("spindoctor.cli.load_config", lambda: config)
    res = CliRunner().invoke(cli, ["ledblinky", "admin-leds", "randomize", "--emulator", "Gun_Games",
                                   "--seed", "7", "--apply", "--no-backup"])
    assert res.exit_code == 0, res.output
    flat = " ".join(unstyle(res.output).split())
    assert re.search(r"changed: 2 control group\(s\) \(0 alwaysActive \+ \d+ color\)", flat), flat
    assert _without_colors(_xml(led_dir)) == _without_colors(CONTROLS_XML)
