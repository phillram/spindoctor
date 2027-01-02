"""Tests for one color per wheel / game (``ledblinky colors unify``) and the
per-game scope of ``ledblinky admin-leds set``.

The fixtures are a small LEDBlinkyControls.xml (a console section with a
DEFAULT and one per-game group, a dotted wheel name and a MAME section), a
Colors.ini, a Color-RGB.ini palette, an input map and HyperSpin databases.
"""
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import escape

import pytest
from click.testing import CliRunner

from spindoctor import ledblinky as lb
from spindoctor.config import Config

SNES = "Super Nintendo Entertainment System"

CONTROLS_XML = """<?xml version="1.0"?>
<dat>
  <emulator emuname="Super_Nintendo_Entertainment_System" emuDesc="">
    <controlGroup groupName="DEFAULT" voice="" numPlayers="2" alternating="0" defaultActive="48,48,48,48" defaultInactive="0,0,0,0" jukebox="0">
      <player number="0">
        <control name="CONTROL_JOY8WAY" voice="8-Way Joystick" primaryControl="1" alwaysActive="0" color="0,0,0" inputCodes="" />
        <control name="UI_CANCEL" voice="" alwaysActive="1" color="Plum" inputCodes="KEYCODE_ESC" />
        <control name="UI_PAUSE" voice="" alwaysActive="1" color="Amber" inputCodes="KEYCODE_P|KEY_MAMEPAUSE" />
        <control name="UI_SELECT" voice="" alwaysActive="0" color="Green" inputCodes="" />
      </player>
      <player number="1">
        <control name="P1_BUTTON1" voice="Button Y" alwaysActive="0" color="Green" inputCodes="KEYCODE_A" />
        <control name="P1_BUTTON2" voice="Button X" alwaysActive="0" color="Blue" inputCodes="KEYCODE_B" />
        <control name="P1_BUTTON3" voice="L Button" alwaysActive="0" color="Black" inputCodes="KEYCODE_C" />
        <control name="P1_BUTTON4" voice="Button B" alwaysActive="0" color="" inputCodes="KEYCODE_D" />
        <control name="P1_BUTTON5" voice="Spare" alwaysActive="0" color="" inputCodes="" />
        <control name="P1_BUTTON9" voice="Start" alwaysActive="0" color="White" inputCodes="KEYCODE_R" />
      </player>
    </controlGroup>
    <controlGroup groupName="Some_Game_(USA)" voice="Some Game (USA)" numPlayers="1" alternating="0" defaultActive="48,48,48,48" defaultInactive="0,0,0,0" jukebox="0">
      <player number="0">
        <control name="UI_CANCEL" voice="" alwaysActive="1" color="Plum" inputCodes="KEYCODE_ESC" />
      </player>
      <player number="1">
        <control name="P1_BUTTON1" voice="Jump" alwaysActive="0" color="Red" inputCodes="KEYCODE_A" />
      </player>
    </controlGroup>
  </emulator>
  <emulator emuname="Tiger_Game" emuDesc="">
    <controlGroup groupName="DEFAULT" voice="" numPlayers="1" alternating="0" defaultActive="48,48,48,48" defaultInactive="0,0,0,0" jukebox="0">
      <player number="1">
        <control name="P1_BUTTON1" voice="A" alwaysActive="0" color="Red" inputCodes="KEYCODE_A" />
      </player>
    </controlGroup>
  </emulator>
  <emulator emuname="MAME" emuDesc="">
    <controlGroup groupName="DEFAULT" voice="" numPlayers="1" alternating="0" defaultActive="48,48,48,48" defaultInactive="0,0,0,0" jukebox="0">
      <player number="0">
        <control name="UI_CANCEL" voice="" alwaysActive="1" color="Plum" inputCodes="KEYCODE_ESC" />
      </player>
    </controlGroup>
  </emulator>
  <controlDefaults>
    <control name="UI_CANCEL" inputCodes="|KEYCODE_ESC" allowConfigPlayerNum="0" />
  </controlDefaults>
</dat>
"""

COLORS_INI = """; header comment
[pacman]
P1_BUTTON1=Red
P1_JOYSTICK=Yellow
P1_START=White
P1_COIN=Black

[galaga]
P1_BUTTON1=Cyan
P1_START = Green

[oldgame]
ledcolor1=FF0000

[other]
P1_BUTTON1=Red
"""

COLOR_RGB = """[Colors]
Black=5,5,5
Off=0,0,0
White=48,48,48
Red=48,0,0
Yellow=48,48,0
Green=0,48,0
Cyan=0,48,48
Blue=0,0,48
Plum=34,9,26
Amber=48,36,0
"""

INPUT_MAP = """<?xml version="1.0" encoding="UTF-8"?>
<dat>
  <ledController type="3" id="1" name="PACLED64">
    <port number="1" label="EXIT" type="R" inputCodes="KEYCODE_ESC"/>
    <port number="4" label="SELECT" type="R" inputCodes="KEYCODE_ENTER"/>
    <port number="7" label="PAUSE" type="R" inputCodes="KEYCODE_P"/>
    <port number="10" label="LMOUSE" type="R" inputCodes=""/>
    <port number="13" label="SEARCH" type="R" inputCodes="KEYCODE_SLASH"/>
  </ledController>
</dat>
"""


def _write_db(root, system, games):
    d = root / "Databases" / system
    d.mkdir(parents=True, exist_ok=True)
    entries = "".join(
        f'<game name="{escape(g)}"><description>{escape(g)}</description></game>' for g in games
    )
    (d / f"{system}.xml").write_text(f'<?xml version="1.0"?><menu>{entries}</menu>',
                                     encoding="utf-8")


@pytest.fixture
def cab(tmp_path):
    led = tmp_path / "LEDBlinky"
    led.mkdir()
    (led / "LEDBlinkyControls.xml").write_text(CONTROLS_XML, encoding="utf-8")
    (led / "Colors.ini").write_text(COLORS_INI, encoding="utf-8")
    (led / "Color-RGB.ini").write_text(COLOR_RGB, encoding="utf-8")
    (led / "LEDBlinkyInputMap.xml").write_text(INPUT_MAP, encoding="utf-8")
    _write_db(tmp_path, SNES, ["Some Game (USA)", "Other Game (USA)", "Tom & Jerry (USA)"])
    _write_db(tmp_path, "MAME", ["pacman", "galaga", "oldgame"])
    _write_db(tmp_path, "Tiger Game.com", ["Lights Out"])
    return tmp_path


@pytest.fixture
def config(cab):
    return Config(ledblinky_dir=str(cab / "LEDBlinky"), hyperspin_dir=str(cab))


def _xml(cab):
    return (cab / "LEDBlinky" / "LEDBlinkyControls.xml").read_text(encoding="utf-8")


def _ini(cab):
    return (cab / "LEDBlinky" / "Colors.ini").read_text(encoding="utf-8")


def _group(text, emu, group):
    emu_m = re.search(rf'<emulator emuname="{re.escape(emu)}".*?</emulator>', text, re.S)
    m = re.search(rf'<controlGroup groupName="{re.escape(group)}".*?</controlGroup>',
                  emu_m.group(0), re.S)
    return m.group(0) if m else None


def _colors(block):
    return dict(re.findall(r'<control name="([^"]+)"[^>]*?\bcolor="([^"]*)"', block))


def _lit_state(text):
    """Every control's keys and alwaysActive: what decides whether it lights."""
    return re.findall(r'<control name="([^"]+)"[^>]*?alwaysActive="([01])"[^>]*?inputCodes="([^"]*)"',
                      text)


# ── unify_colors: one wheel ───────────────────────────────────────────────────

def test_wheel_gets_one_color_and_nothing_lights_or_darkens(config, cab):
    before = _xml(cab)
    result = lb.unify_colors(config, "Cyan", system=SNES, dry_run=False, backup=False)
    after = _xml(cab)
    assert result.emulator == "Super_Nintendo_Entertainment_System"
    colors = _colors(_group(after, "Super_Nintendo_Entertainment_System", "DEFAULT"))
    for name in ("UI_CANCEL", "UI_PAUSE", "UI_SELECT", "P1_BUTTON1", "P1_BUTTON2",
                 "P1_BUTTON4", "P1_BUTTON9"):
        assert colors[name] == "Cyan", name
    # Dark on purpose stays dark; a blank control with no key stays blank.
    assert colors["CONTROL_JOY8WAY"] == "0,0,0"
    assert colors["P1_BUTTON3"] == "Black"
    assert colors["P1_BUTTON5"] == ""
    assert result.kept_dark == 1  # the Black button (it has a key)
    # The per-game group on the same wheel changes too.
    assert set(_colors(_group(after, "Super_Nintendo_Entertainment_System",
                              "Some_Game_(USA)")).values()) == {"Cyan"}
    assert result.xml_groups_changed == 2
    # Which buttons light is untouched, and other wheels are untouched.
    assert _lit_state(before) == _lit_state(after)
    assert _group(after, "Tiger_Game", "DEFAULT") == _group(before, "Tiger_Game", "DEFAULT")
    assert _group(after, "MAME", "DEFAULT") == _group(before, "MAME", "DEFAULT")
    # Only color attributes changed: strip them and the files are the same.
    strip = lambda t: re.sub(r'\bcolor="[^"]*"', 'color=""', t)  # noqa: E731
    assert strip(before) == strip(after)
    ET.fromstring(after.encode("utf-8"))  # still valid XML
    # SNES game names have no Colors.ini sections: Colors.ini is untouched.
    assert _ini(cab) == COLORS_INI
    assert result.wheel_games == 3


def test_keep_admin_leaves_exit_pause_select(config, cab):
    lb.unify_colors(config, "Cyan", system=SNES, keep_admin=True, dry_run=False, backup=False)
    colors = _colors(_group(_xml(cab), "Super_Nintendo_Entertainment_System", "DEFAULT"))
    assert (colors["UI_CANCEL"], colors["UI_PAUSE"], colors["UI_SELECT"]) == ("Plum", "Amber", "Green")
    assert colors["P1_BUTTON1"] == "Cyan"


def test_dry_run_writes_nothing_but_counts(config, cab):
    result = lb.unify_colors(config, "Cyan", system=SNES)
    assert result.dry_run
    assert result.xml_controls_changed == 9
    assert result.replaced["Plum"] == 2
    assert result.replaced["(blank)"] == 1
    assert _xml(cab) == CONTROLS_XML
    assert result.xml_backup_path is None


def test_mame_wheel_changes_its_colors_ini_sections(config, cab):
    result = lb.unify_colors(config, "Blue", system="MAME", dry_run=False, backup=False)
    ini = _ini(cab)
    assert "[pacman]\nP1_BUTTON1=Blue\nP1_JOYSTICK=Blue\nP1_START=Blue\nP1_COIN=Black\n" in ini
    assert "P1_START = Blue" in ini              # spacing around "=" kept
    assert "ledcolor1=FF0000" in ini             # old hex format left as it is
    assert "[other]\nP1_BUTTON1=Red" in ini      # not on the MAME wheel
    assert ini.startswith("; header comment\n")
    assert result.ini_sections_changed == 2
    assert result.ini_keys_changed == 5
    assert result.ini_sections_old_format == 1
    # No keys were added.
    assert ini.count("=") == COLORS_INI.count("=")
    assert _colors(_group(_xml(cab), "MAME", "DEFAULT")) == {"UI_CANCEL": "Blue"}


def test_wheel_name_cut_at_last_dot(config, cab):
    result = lb.unify_colors(config, "Green", system="Tiger Game.com", dry_run=False, backup=False)
    assert result.emulator == "Tiger_Game"
    assert _colors(_group(_xml(cab), "Tiger_Game", "DEFAULT")) == {"P1_BUTTON1": "Green"}


def test_wheel_without_a_section_changes_nothing_in_xml(config, cab):
    _write_db(cab, "Atari 2600", ["Pitfall"])
    result = lb.unify_colors(config, "Green", system="Atari 2600", dry_run=False, backup=False)
    assert result.emulator is None
    assert result.xml_controls_changed == 0
    assert _xml(cab) == CONTROLS_XML


def test_color_name_matched_without_case(config, cab):
    result = lb.unify_colors(config, "cyan", system=SNES)
    assert result.color == "Cyan"


# ── unify_colors: one game ────────────────────────────────────────────────────

def test_one_game_with_its_own_group(config, cab):
    lb.unify_colors(config, "Yellow", system=SNES, games=["Some Game (USA)"],
                    dry_run=False, backup=False)
    text = _xml(cab)
    assert set(_colors(_group(text, "Super_Nintendo_Entertainment_System",
                              "Some_Game_(USA)")).values()) == {"Yellow"}
    # The wheel's DEFAULT keeps its colors.
    assert _group(text, "Super_Nintendo_Entertainment_System", "DEFAULT") == \
        _group(CONTROLS_XML, "Super_Nintendo_Entertainment_System", "DEFAULT")


def test_one_game_without_a_group_gets_a_copy_of_default(config, cab):
    result = lb.unify_colors(config, "Yellow", system=SNES, games=["Other Game (USA)"],
                             dry_run=False, backup=False)
    text = _xml(cab)
    assert result.xml_groups_added == 1
    group = _group(text, "Super_Nintendo_Entertainment_System", "Other_Game_(USA)")
    assert group is not None
    assert 'voice="Other Game (USA)"' in group
    colors = _colors(group)
    assert colors["P1_BUTTON1"] == colors["UI_CANCEL"] == "Yellow"
    assert colors["P1_BUTTON3"] == "Black"   # still dark
    # Same buttons as DEFAULT, so it lights exactly the same buttons.
    default = _group(text, "Super_Nintendo_Entertainment_System", "DEFAULT")
    assert _lit_state(group) == _lit_state(default)
    assert _colors(default)["P1_BUTTON1"] == "Green"
    ET.fromstring(text.encode("utf-8"))


def test_game_name_with_ampersand_is_escaped(config, cab):
    lb.unify_colors(config, "Red", system=SNES, games=["Tom & Jerry (USA)"],
                    dry_run=False, backup=False)
    text = _xml(cab)
    assert 'groupName="Tom_&amp;_Jerry_(USA)"' in text
    ET.fromstring(text.encode("utf-8"))
    # Running it again reuses that group instead of adding a second one.
    result = lb.unify_colors(config, "Blue", system=SNES, games=["Tom & Jerry (USA)"],
                             dry_run=False, backup=False)
    assert result.xml_groups_added == 0
    assert _xml(cab).count("Tom_&amp;_Jerry_(USA)") == 1


def test_one_mame_rom(config, cab):
    result = lb.unify_colors(config, "White", system="MAME", games=["galaga"],
                             dry_run=False, backup=False)
    ini = _ini(cab)
    assert "[galaga]\nP1_BUTTON1=White\nP1_START = White\n" in ini
    assert "[pacman]\nP1_BUTTON1=Red" in ini
    # A MAME game's group lists the buttons it lights: no copy of DEFAULT
    # (which would light DEFAULT's buttons) is made for a game without one.
    assert result.xml_groups_added == 0
    assert result.games_without_group == ["galaga"]
    assert _xml(cab) == CONTROLS_XML


def test_mame_rom_with_its_own_group_changes_only_that_group(config, cab):
    xml = cab / "LEDBlinky" / "LEDBlinkyControls.xml"
    xml.write_text(CONTROLS_XML.replace(
        '  </emulator>\n  <controlDefaults>',
        '    <controlGroup groupName="galaga" voice="Galaga" numPlayers="1">\n'
        '      <player number="1">\n'
        '        <control name="P1_BUTTON1" voice="Fire" color="Red" />\n'
        '        <control name="P1_JOYSTICK_LEFT" voice="" color="" />\n'
        '      </player>\n'
        '    </controlGroup>\n'
        '  </emulator>\n  <controlDefaults>'), encoding="utf-8")
    lb.unify_colors(config, "White", system="MAME", games=["galaga"], dry_run=False, backup=False)
    text = _xml(cab)
    assert _colors(_group(text, "MAME", "galaga")) == {"P1_BUTTON1": "White", "P1_JOYSTICK_LEFT": ""}
    assert _colors(_group(text, "MAME", "DEFAULT")) == {"UI_CANCEL": "Plum"}


def test_admin_set_refuses_mame_game_without_group(config, cab):
    with pytest.raises(ValueError, match="can't be changed alone"):
        lb.set_admin_led_controls(config, {"exit": "off"}, emulator="MAME", games=["galaga"])
    assert _xml(cab) == CONTROLS_XML


def test_copy_that_changes_nothing_is_not_kept(config, cab):
    lb.unify_colors(config, "Cyan", system=SNES, dry_run=False, backup=False)
    result = lb.unify_colors(config, "Cyan", system=SNES, games=["Other Game (USA)"],
                             dry_run=False, backup=False)
    assert result.changes == 0
    assert "Other_Game_(USA)" not in _xml(cab)


def test_unify_does_not_keep_noop_clone_when_another_game_changes(config, cab):
    lb.unify_colors(config, "Cyan", system=SNES, dry_run=False, backup=False)
    lb.unify_colors(config, "Red", system=SNES, games=["Some Game (USA)"],
                    dry_run=False, backup=False)
    result = lb.unify_colors(
        config, "Cyan", system=SNES, games=["Some Game (USA)", "Other Game (USA)"],
        dry_run=False, backup=False,
    )
    assert result.xml_controls_changed > 0
    assert result.xml_groups_added == 0
    assert "Other_Game_(USA)" not in _xml(cab)


def test_admin_set_does_not_keep_noop_clone_when_another_game_changes(config, cab):
    lb.set_admin_led_controls(
        config, {"exit": "off"}, emulator="Super_Nintendo_Entertainment_System",
        games=["Some Game (USA)"], dry_run=False, backup=False,
    )
    result = lb.set_admin_led_controls(
        config, {"exit": "Plum"}, emulator="Super_Nintendo_Entertainment_System",
        games=["Some Game (USA)", "Other Game (USA)"], dry_run=False, backup=False,
    )
    assert result.groups_changed > 0
    assert result.groups_added == 0
    assert "Other_Game_(USA)" not in _xml(cab)


# ── unify_colors: whole cabinet and errors ────────────────────────────────────

def test_every_wheel(config, cab):
    result = lb.unify_colors(config, "Red", dry_run=False, backup=False)
    text = _xml(cab)
    assert _colors(_group(text, "MAME", "DEFAULT")) == {"UI_CANCEL": "Red"}
    assert _colors(_group(text, "Tiger_Game", "DEFAULT")) == {"P1_BUTTON1": "Red"}
    assert "[other]\nP1_BUTTON1=Red" in _ini(cab)
    assert "Cyan" not in _ini(cab)
    # The global control definitions have no color and are untouched.
    assert '<control name="UI_CANCEL" inputCodes="|KEYCODE_ESC" allowConfigPlayerNum="0" />' in text
    assert result.ini_sections_changed == 2  # pacman, galaga ([other] is already Red)


def test_backups_are_made(config, cab):
    result = lb.unify_colors(config, "Red", dry_run=False, backup=True)
    assert result.xml_backup_path is not None and result.xml_backup_path.exists()
    assert result.ini_backup_path is not None and result.ini_backup_path.exists()


@pytest.mark.parametrize("color", ["Black", "Off"])
def test_dark_color_refused(config, color):
    with pytest.raises(ValueError, match="dim glow"):
        lb.unify_colors(config, color, system=SNES)


def test_unknown_color_refused(config):
    with pytest.raises(ValueError, match="Unknown color"):
        lb.unify_colors(config, "Fuchsia", system=SNES)


def test_game_needs_system(config):
    with pytest.raises(ValueError, match="needs --system"):
        lb.unify_colors(config, "Red", games=["pacman"])


def test_game_not_on_wheel_refused(config, cab):
    with pytest.raises(ValueError, match="Not on the MAME wheel: dkong"):
        lb.unify_colors(config, "Red", system="MAME", games=["dkong"])
    assert _xml(cab) == CONTROLS_XML


# ── admin-leds set: one game, missing controls, unlightable buttons ───────────

def test_admin_set_one_game(config, cab):
    result = lb.set_admin_led_controls(
        config, {"exit": "off"}, emulator="Super_Nintendo_Entertainment_System",
        games=["Other Game (USA)"], dry_run=False, backup=False,
    )
    text = _xml(cab)
    assert result.groups_added == 1
    game = _group(text, "Super_Nintendo_Entertainment_System", "Other_Game_(USA)")
    assert re.search(r'name="UI_CANCEL"[^>]*alwaysActive="0"[^>]*inputCodes=""', game)
    # The wheel's DEFAULT and the other game keep Exit lit.
    for g in ("DEFAULT", "Some_Game_(USA)"):
        block = _group(text, "Super_Nintendo_Entertainment_System", g)
        assert re.search(r'name="UI_CANCEL"[^>]*alwaysActive="1"[^>]*KEYCODE_ESC', block), g


def test_admin_set_games_needs_emulator(config):
    with pytest.raises(ValueError, match="requires --system or --emulator"):
        lb.set_admin_led_controls(config, {"exit": "off"}, games=["x"])


def test_admin_set_add_missing_lights_groups_without_the_control(config, cab):
    # Without add_missing the per-game group (no UI_PAUSE) is skipped.
    plain = lb.set_admin_led_controls(config, {"pause": "Red"},
                                      emulator="Super_Nintendo_Entertainment_System")
    assert plain.controls_added == 0
    result = lb.set_admin_led_controls(
        config, {"pause": "Red"}, emulator="Super_Nintendo_Entertainment_System",
        add_missing=True, dry_run=False, backup=False,
    )
    assert result.controls_added == 1
    game = _group(_xml(cab), "Super_Nintendo_Entertainment_System", "Some_Game_(USA)")
    assert re.search(r'<control name="UI_PAUSE" voice="" alwaysActive="1" color="Red" '
                     r'inputCodes="KEYCODE_P\|KEY_MAMEPAUSE" />', game)
    ET.fromstring(_xml(cab).encode("utf-8"))


def test_admin_set_reports_button_with_no_led_port(config):
    result = lb.set_admin_led_controls(config, {"exit": "Red"}, on_buttons=["lmouse", "search"],
                                       emulator="Super_Nintendo_Entertainment_System")
    assert result.no_port == {"lmouse": "MOUSECODE_1_BUTTON1"}


def test_admin_set_without_input_map_reports_nothing(config, cab):
    (cab / "LEDBlinky" / "LEDBlinkyInputMap.xml").unlink()
    result = lb.set_admin_led_controls(config, on_buttons=["lmouse"],
                                       emulator="Super_Nintendo_Entertainment_System")
    assert result.no_port == {}


@pytest.mark.parametrize("options, changed", [
    (["--games", "Some Game (USA)"], {"Some_Game_(USA)"}),
    (["--game", "Legend, The (USA)"], {"Legend,_The_(USA)"}),
])
def test_cli_randomize_changes_only_the_games_named(monkeypatch, config, cab, options, changed):
    """It gave every group of the wheel new colors."""
    _write_db(cab, SNES, ["Some Game (USA)", "Legend, The (USA)"])
    res = _cli(monkeypatch, config, ["ledblinky", "admin-leds", "randomize", *options, "--seed", "1", "--emulator",
                                      "Super_Nintendo_Entertainment_System", "--apply", "--no-backup"])
    assert res.exit_code == 0, res.output
    names = ["DEFAULT", "Some_Game_(USA)", "Legend,_The_(USA)"]
    old, new = ([_group(t, "Super_Nintendo_Entertainment_System", n) for n in names] for t in (CONTROLS_XML, _xml(cab)))
    assert {n for n, a, b in zip(names, old, new) if a != b} == changed
    assert f"Scope: {options[1]} on Super" in res.flat


def test_randomize_games_names_group_like_ledblinky(config, cab):
    lb.randomize_admin_led_controls(config, emulator="Super_Nintendo_Entertainment_System",
                                    games=["Other Game (USA)"], dry_run=False, backup=False)
    assert 'groupName="Other_Game_(USA)"' in _xml(cab)


# ── CLI ───────────────────────────────────────────────────────────────────────

def _cli(monkeypatch, config, args):
    """Run the CLI; ``output`` with styling and line wrapping removed."""
    from click import unstyle

    from spindoctor.cli import cli
    monkeypatch.setattr("spindoctor.cli.load_config", lambda: config)
    result = CliRunner().invoke(cli, args)
    result.flat = " ".join(unstyle(result.output).split())
    return result


def test_cli_unify_dry_run_then_apply(monkeypatch, config, cab):
    res = _cli(monkeypatch, config, ["ledblinky", "colors", "unify", "--color", "Cyan",
                                      "--system", SNES])
    assert res.exit_code == 0, res.output
    assert "Dry-run" in res.flat
    assert _xml(cab) == CONTROLS_XML
    res = _cli(monkeypatch, config, ["ledblinky", "colors", "unify", "--color", "Cyan",
                                      "--system", SNES, "--game", "Other Game (USA)",
                                      "--apply", "--no-backup", "--verbose"])
    assert res.exit_code == 0, res.output
    assert "Other_Game_(USA)" in _xml(cab)
    assert "Plum" in res.flat   # --verbose lists the colors replaced


def test_cli_unify_bad_color_exits_1(monkeypatch, config):
    res = _cli(monkeypatch, config, ["ledblinky", "colors", "unify", "--color", "Black"])
    assert res.exit_code == 1
    assert "dim glow" in res.flat


def test_cli_admin_set_games_and_no_port(monkeypatch, config, cab):
    res = _cli(monkeypatch, config, ["ledblinky", "admin-leds", "set", "--lmouse-on",
                                      "--emulator", "Super_Nintendo_Entertainment_System",
                                      "--games", "Other Game (USA)"])
    assert res.exit_code == 0, res.output
    assert "Can't light lmouse" in res.flat
    assert "MOUSECODE_1_BUTTON1" in res.flat


def test_cli_admin_set_takes_the_wheels_own_name(monkeypatch, config, cab):
    """The command wanted the name in LEDBlinkyControls.xml, which only that file shows."""
    command = ["ledblinky", "admin-leds", "set", "--exit", "off"]
    for args, said in [(["--system", "Atari 2600"], "has no lights for Atari 2600 yet"),
                       (["--system", SNES, "--emulator", "MAME"], "give one of them")]:
        res = _cli(monkeypatch, config, [*command, *args, "--apply"])
        assert res.exit_code == 1 and said in res.flat and _xml(cab) == CONTROLS_XML
    by_emulator = _cli(monkeypatch, config, [*command, "--emulator", "Super_Nintendo_Entertainment_System"])
    by_system = _cli(monkeypatch, config, [*command, "--system", SNES])
    assert by_system.exit_code == 0 and by_system.flat == by_emulator.flat


def test_cli_unify_preview_counts_the_games_with_their_own_colors(monkeypatch, config):
    res = _cli(monkeypatch, config, ["ledblinky", "colors", "unify", "--color", "White"])
    assert "Games with colors of their own: 4" in res.flat
    assert "Games would change: 7 on 3 wheel(s)" in res.flat


# Color names an older SpinDoctor, or a text editor, put in Color-RGB.ini.

@pytest.fixture
def odd_colors(cab, config):
    config.roms_dir = str(cab / "ROMs")
    (cab / "ROMs").mkdir()
    palette = cab / "LEDBlinky" / "Color-RGB.ini"
    palette.write_text(COLOR_RGB + "Red & Gold=48,24,0\n[x]=10,10,40\n", encoding="utf-8")
    return cab


def _snes_exit(cab):
    """Exit's color in each SNES group, as LEDBlinky's XML reader sees it."""
    root = ET.fromstring(_xml(cab).encode("utf-8"))
    return [c.get("color") for e in root.iter("emulator") if e.get("emuname").startswith("Super")
            for c in e.iter("control") if c.get("name") == "UI_CANCEL"]


@pytest.mark.parametrize("command", [["set", "--exit", "Red & Gold"],
                                     ["randomize", "--buttons", "exit"]])
def test_admin_leds_write_a_color_with_an_ampersand(monkeypatch, config, odd_colors, command):
    """It was written as it is, and LEDBlinky couldn't read the file any more."""
    if command[0] == "randomize":
        (odd_colors / "LEDBlinky" / "Color-RGB.ini").write_text("[Colors]\nRed & Gold=48,24,0\n", encoding="utf-8")
    args = ["ledblinky", "admin-leds", *command, "--emulator", "Super_Nintendo_Entertainment_System",
            "--apply", "--no-backup"]
    assert _cli(monkeypatch, config, args).exit_code == 0
    assert _snes_exit(odd_colors) == ["Red & Gold"] * 2
    assert "1 control group(s)" not in _cli(monkeypatch, config, args).flat     # nothing left to change
    shown = _cli(monkeypatch, config, ["ledblinky", "admin-leds", "show", "--emulator",
                                       "Super_Nintendo_Entertainment_System"]).flat
    assert "Red & Gold×2" in shown


def test_renaming_a_color_with_an_ampersand_takes_its_buttons_along(monkeypatch, config, odd_colors):
    lb.unify_colors(config, "Red & Gold", system=SNES, dry_run=False, backup=False)
    res = _cli(monkeypatch, config, ["ledblinky", "colors", "edit", "Red & Gold", "--name", "Gold",
                                      "--apply", "--no-backup"])
    assert res.exit_code == 0 and _snes_exit(odd_colors) == ["Gold"] * 2


@pytest.mark.parametrize("args, shown", [
    (["colors", "list"], "[x]"),
    (["colors", "unify", "--color", "[x]", "--system", SNES], "[x] for Super"),
    (["colors", "add", "[y]", "--hex", "FF0000"], "'[y]' contains characters that aren't allowed"),
    (["admin-leds", "set", "--exit", "[x]"], "exit → [x] (lit)"),
    (["admin-leds", "add", "--exit", "[y]"], "'[y]'"),
])
def test_cli_shows_a_color_name_in_brackets(monkeypatch, config, odd_colors, args, shown):
    assert shown in _cli(monkeypatch, config, ["ledblinky", *args]).flat


# A wheel with "&" in its name, as LEDBlinkyControls.xml stores it.

def test_wheel_names_are_plain_text(monkeypatch, config, cab):
    xml = cab / "LEDBlinky" / "LEDBlinkyControls.xml"
    xml.write_text(CONTROLS_XML.replace("Tiger_Game", "Game_&amp;_Watch"), encoding="utf-8")
    assert "Game_&_Watch" in lb.list_admin_led_emulators(config)
    for name in ("Game_&_Watch", "Game_&amp;_Watch"):       # as older versions listed it
        assert lb.add_admin_led_controls(config, emulator=name).groups_changed == 1
    assert "Game_&_Watch" in _cli(monkeypatch, config, ["ledblinky", "admin-leds", "show", "--by-console"]).flat


def test_pause_off_with_a_button_that_lights_through_it_is_refused(monkeypatch, config, cab):
    """It said that it turned Search on, then skipped it."""
    res = _cli(monkeypatch, config, ["ledblinky", "admin-leds", "set", "--pause", "off", "--search-on",
                                      "--emulator", "Super_Nintendo_Entertainment_System", "--apply"])
    assert res.exit_code == 1 and "needs Pause lit" in res.flat
    assert _xml(cab) == CONTROLS_XML


# ── no lights set up, and wheels that don't use Colors.ini ────────────────────

@pytest.mark.parametrize("args, said", [
    (["--system", "Atari 2600"], "no lights are set up yet for Atari 2600. Run `spindoctor ledblinky profiles`"),
    (["--system", "MAME", "--game", "newgame"],
     "no lights are set up yet for newgame on MAME. Run `spindoctor ledblinky setup`"),
    (["--system", "MAME", "--game", "redgame"], "already all Red"),
])
def test_cli_unify_says_when_no_lights_are_set_up(monkeypatch, config, cab, args, said):
    _write_db(cab, "Atari 2600", ["Pitfall"])
    _write_db(cab, "MAME", ["newgame", "redgame"])
    with (cab / "LEDBlinky" / "Colors.ini").open("a", encoding="utf-8") as fh:
        fh.write("\n[redgame]\nP1_BUTTON1=Red\n")
    assert said in _cli(monkeypatch, config, ["ledblinky", "colors", "unify", "--color", "Red", *args]).flat


@pytest.mark.parametrize("args, said", [
    (["--system", SNES], "its entries alone light nothing on " + SNES),
    (["--system", "MAME"], "1 of the new entries are for MAME games."),
    ([], "4 of the entries are for games on wheels without MAME in the name."),
])
def test_cli_fill_defaults_says_what_its_entries_do(monkeypatch, config, cab, args, said):
    _write_db(cab, "MAME", ["pacman", "newgame"])
    res = _cli(monkeypatch, config, ["ledblinky", "fill-defaults", *args])
    assert res.exit_code == 0 and said in res.flat


def test_cli_fill_defaults_refuses_a_wheel_that_isnt_there(monkeypatch, config):
    """It said that every ROM already has an entry."""
    res = _cli(monkeypatch, config, ["ledblinky", "fill-defaults", "--system", "MAMEE", "--apply"])
    assert res.exit_code == 1 and "did you mean MAME?" in res.flat


# ── inspect-rom ───────────────────────────────────────────────────────────────

def test_cli_inspect_finds_a_console_games_own_lights(monkeypatch, config, cab):
    """It looked for the game in Colors.ini and controls.ini, and said that it has no entry."""
    config.output_dir = str(cab / "out")
    monkeypatch.setattr(lb, "load_listxml_all", lambda *args, **kwargs: {})
    res = _cli(monkeypatch, config, ["ledblinky", "inspect-rom", "Some Game (USA)"])
    assert "ROM entry found" in res.flat and "emulator=Super_Nintendo_Entertainment_System" in res.flat
    assert "P1_BUTTON1: Red" in res.flat
    assert "NOT FOUND" not in res.flat and "colors normalize" not in res.flat


def test_cli_inspect_shows_a_lowercase_name(monkeypatch, config, cab):
    config.output_dir = str(cab / "out")
    monkeypatch.setattr(lb, "load_listxml_all", lambda *args, **kwargs: {})
    res = _cli(monkeypatch, config, ["ledblinky", "inspect-rom", "pacman"])
    assert "ROM Inspection — [pacman]" in res.flat and "Found [pacman] —" in res.flat
    report, = (cab / "out" / "diagnostics").glob("*.txt")
    assert "Found [pacman] —" in report.read_text(encoding="utf-8")


ONE_COLOR_GAMES = "[pacman]\nP1_BUTTON1=Red\nP1_START=Red\n\n[galaga]\nP1_BUTTON1=White\n"


def test_cli_fill_override_says_which_colors_it_replaces(monkeypatch, config, cab):
    """A game someone had made all Red was counted with the untouched ones."""
    (cab / "LEDBlinky" / "Colors.ini").write_text(ONE_COLOR_GAMES, encoding="utf-8")
    res = _cli(monkeypatch, config, ["ledblinky", "fill-defaults", "--override-uniform", "--system", "MAME"])
    assert res.exit_code == 0, res.output
    assert "colors lost : 1 of them had another color: Red (1)" in res.flat


@pytest.mark.parametrize("override, asks", [(True, True), (False, False)])
def test_gui_fill_override_asks_before_it_replaces_a_color(monkeypatch, config, cab, override, asks):
    (cab / "LEDBlinky" / "Colors.ini").write_text(ONE_COLOR_GAMES, encoding="utf-8")
    app = _fill_app(monkeypatch, _fd_every_var=False, _uc_system_var="MAME", _fd_override_uniform_var=override)
    asked = _ask_with(monkeypatch, app, config, False)
    app._global_apply_var.set(True)
    app._run_fill_defaults()
    assert bool(app.ran) is not asks
    assert ["Red (1)" in text for text in asked] == [True] * asks


@pytest.mark.parametrize("game", ["Legend, The (USA)", "legend,_the_(usa)"])
def test_cli_admin_set_takes_a_game_name_with_a_comma(monkeypatch, config, cab, game):
    """It added a game named "Legend" and one named "The (USA)"."""
    _write_db(cab, SNES, ["Legend, The (USA)", "Other Game (USA)"])
    res = _cli(monkeypatch, config, ["ledblinky", "admin-leds", "set", "--exit", "off", "--emulator",
                                      "Super_Nintendo_Entertainment_System", "--game", game, "--apply", "--no-backup"])
    assert res.exit_code == 0, res.output
    groups = re.findall(r'groupName="([^"]+)"', _xml(cab))
    assert [g.lower() for g in groups if "egend" in g] == ["legend,_the_(usa)"] and len(groups) == 5


@pytest.mark.parametrize("args", [
    ["set", "--exit", "off", "--game", "Lengend"], ["set", "--exit", "off", "--games", "Other Game (USA),Lengend"],
    ["randomize", "--games", "Lengend"],
])
def test_cli_admin_leds_refuse_a_game_that_isnt_on_the_wheel(monkeypatch, config, cab, args):
    res = _cli(monkeypatch, config, ["ledblinky", "admin-leds", *args, "--emulator",
                                      "Super_Nintendo_Entertainment_System", "--apply"])
    assert res.exit_code == 1 and "Lengend" in res.flat and "isn't on" in res.flat
    assert _xml(cab) == CONTROLS_XML


@pytest.mark.parametrize("database", [None, "<menu><game name="])
def test_cli_admin_leds_take_any_game_without_the_wheels_database(monkeypatch, config, cab, database):
    """There is no list to check the name against, and the games on it were refused."""
    path = Path(config.databases_dir) / SNES / f"{SNES}.xml"
    path.unlink()
    if database:
        path.write_text(database, encoding="utf-8")
    res = _cli(monkeypatch, config, ["ledblinky", "admin-leds", "set", "--exit", "off", "--emulator",
                                      "Super_Nintendo_Entertainment_System", "--game", "New Game (USA)", "--apply"])
    assert res.exit_code == 0, res.output
    assert 'groupName="New_Game_(USA)"' in _xml(cab)


# ── random colors for one wheel or game ───────────────────────────────────────

def test_randomize_one_wheel_changes_only_its_lit_buttons(config, cab):
    before = _xml(cab)
    result = lb.randomize_entry_colors(config, system=SNES, seed=3, dry_run=False, backup=False)
    after = _xml(cab)
    section = "Super_Nintendo_Entertainment_System"
    old, new = (_colors(_group(text, section, "DEFAULT")) for text in (before, after))
    lit = {"P1_BUTTON1", "P1_BUTTON2", "P1_BUTTON9"}
    assert len({new[name] for name in lit}) == 3            # three colors stay three colors
    assert {name for name in old if old[name] != new[name]} <= lit
    assert result.kept_dark == 2 and _lit_state(before) == _lit_state(after)
    assert (result.wheels_changed, result.games_changed) == (1, 3)
    for other in ("Tiger_Game", "MAME"):
        assert _group(after, other, "DEFAULT") == _group(before, other, "DEFAULT")
    assert _ini(cab) == COLORS_INI


@pytest.mark.parametrize("game, group", [("Other Game (USA)", "Other_Game_(USA)"), ("Some Game (USA)", "Some_Game_(USA)")])
def test_randomize_one_game_leaves_its_wheel_alone(config, cab, game, group):
    before = _xml(cab)
    lb.randomize_entry_colors(config, system=SNES, games=[game], seed=3, dry_run=False, backup=False)
    after = _xml(cab)
    section = "Super_Nintendo_Entertainment_System"
    default = _group(before, section, "DEFAULT")
    assert _group(after, section, "DEFAULT") == default
    was = _colors(_group(before, section, group) or default)
    now = _colors(_group(after, section, group))
    assert now.keys() == was.keys() and now != was and now["UI_CANCEL"] == "Plum"


def test_randomize_one_mame_game_changes_only_its_section(config, cab):
    """A copy of DEFAULT in the XML would light DEFAULT's buttons in it."""
    before = _xml(cab)
    lb.randomize_entry_colors(config, system="MAME", games=["pacman"], seed=3, dry_run=False, backup=False)
    assert _xml(cab) == before
    pacman, rest = _ini(cab).split("[galaga]")
    assert rest == COLORS_INI.split("[galaga]")[1]
    assert pacman != COLORS_INI.split("[galaga]")[0] and "P1_COIN=Black" in pacman


def test_randomize_every_wheel_changes_both_files(config, cab):
    lb.randomize_entry_colors(config, seed=3, dry_run=False, backup=False)
    assert _xml(cab) == CONTROLS_XML                        # as before: Colors.ini only
    result = lb.randomize_entry_colors(config, every_wheel=True, seed=3, dry_run=False, backup=False)
    assert _colors(_group(_xml(cab), "Tiger_Game", "DEFAULT"))["P1_BUTTON1"] != "Red"
    assert _ini(cab) != COLORS_INI and result.wheels_changed == 3


@pytest.mark.parametrize("options, error", [
    (["--game", "pacman"], "--game needs --system"),
    (["--system", SNES, "--game", "pacman"], f"Not on the {SNES} wheel: pacman"),
])
def test_cli_randomize_refuses_a_game_it_cant_place(monkeypatch, config, cab, options, error):
    res = _cli(monkeypatch, config, ["ledblinky", "colors", "randomize", *options, "--apply"])
    assert res.exit_code == 1 and error in res.flat
    assert _xml(cab) == CONTROLS_XML and _ini(cab) == COLORS_INI


def test_cli_randomize_one_wheel_previews_then_applies(monkeypatch, config, cab):
    command = ["ledblinky", "colors", "randomize", "--system", SNES]
    res = _cli(monkeypatch, config, command)
    assert "Games would update: 3 on 1 wheel(s)" in res.flat and "--apply" in res.flat
    assert _xml(cab) == CONTROLS_XML
    assert _cli(monkeypatch, config, [*command, "--apply"]).exit_code == 0 and _xml(cab) != CONTROLS_XML


def test_randomize_never_gives_a_button_the_color_it_has(config, cab):
    """One in so many games came out as it was, which looked like a missed game."""
    (cab / "LEDBlinky" / "Color-RGB.ini").write_text("[Colors]\nBlack=0,0,0\nRed=48,0,0\nBlue=0,0,48\n", encoding="utf-8")
    seen = []
    for _ in range(12):
        lb.randomize_entry_colors(config, system="Tiger Game.com", dry_run=False, backup=False)
        seen.append(_colors(_group(_xml(cab), "Tiger_Game", "DEFAULT"))["P1_BUTTON1"])
    assert seen == ["Blue", "Red"] * 6


# ── what the lights are set to now ────────────────────────────────────────────

@pytest.mark.parametrize("system, game, text", [
    (SNES, "Some Game (USA)", "Red. Exit Plum"),
    (SNES, "Other Game (USA)", "Green, Blue, and White. Exit Plum, Pause Amber, Select off"),
    (SNES, None, "Blue, Green, Red, and White. Exit Plum, Pause Amber, Select off"),
    ("Tiger Game.com", "Lights Out", "Red"),
    ("MAME", "pacman", "Red, Yellow, and White. Exit Plum"),
    ("MAME", "oldgame", "Exit Plum"),
    ("MAME", None, "Cyan, Green, Red, White, and Yellow. Exit Plum"),
    ("Colecovision", None, ""),
])
def test_colors_now(config, system, game, text):
    assert lb.colors_now(config, system, game).text == text


def test_colors_now_says_when_a_game_follows_its_wheel(config, cab):
    assert lb.colors_now(config, SNES, "Some Game (USA)").own
    assert not lb.colors_now(config, SNES, "Other Game (USA)").own
    assert lb.colors_now(config, "MAME", "oldgame").old_format
    assert lb.colors_now(config, SNES).games_with_own == 1
    # Other colors in one game: the wheel's most used one, and that it isn't the only one.
    lb.set_admin_led_controls(config, {"exit": "Red"}, emulator="Super_Nintendo_Entertainment_System",
                              games=["Some Game (USA)"], dry_run=False, backup=False)
    lb.set_admin_led_controls(config, {"exit": "Plum"}, emulator="Super_Nintendo_Entertainment_System",
                              games=["Other Game (USA)"], dry_run=False, backup=False, add_missing=True)
    assert "Exit mostly Plum" in lb.colors_now(config, SNES).text


# ── GUI: the LEDBlinky page's one-color box and admin game field ──────────────

class _Value:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


def _gui_app(monkeypatch, **values):
    """The LEDBlinky page with SNES picked in the sidebar, and every box as it starts."""
    from spindoctor import gui
    app = object.__new__(gui._SpinDoctorGUI)
    fields = {"_uc_system_var": SNES, "_uc_every_var": False, "_uc_game_var": gui._UC_EVERY_GAME,
              "_led_color_mode_var": "one", "_uc_color_var": "White", "_uc_keep_admin_var": False,
              "_rz_seed_var": "", "_led_ingame_add_missing_var": False,
              "_global_apply_var": False, "_global_verbose_var": False}
    for name, value in {**fields, **values}.items():
        setattr(app, name, _Value(value))
    app._led_ingame_vars = {name: _Value(gui._LED_NO_CHANGE) for name in ("exit", "pause", "select")}
    app._led_ingame_off_vars = {name: _Value(gui._LED_NO_CHANGE) for name in ("search", "lmouse", "rmouse")}
    app.flashed = []
    app._flash_validation = app.flashed.append
    app.ran = []
    monkeypatch.setattr(app, "_run_cli", lambda binary, args: app.ran.append(args))
    return app


RANDOM = {"_led_color_mode_var": "random"}


@pytest.mark.parametrize("values, sent", [
    ({"_uc_color_var": "Blue", "_uc_keep_admin_var": True},
     ["unify", "--color", "Blue", "--system", SNES, "--game", "Some Game (USA)", "--keep-admin"]),
    ({**RANDOM, "_rz_seed_var": " 42 "},
     ["randomize", "--system", SNES, "--game", "Some Game (USA)", "--seed", "42"]),
])
def test_gui_sets_the_colors_of_one_game(monkeypatch, values, sent):
    """One game is what was asked for, so nothing more is asked."""
    app = _gui_app(monkeypatch, _uc_game_var="Some Game (USA)", _global_apply_var=True, **values)
    app._run_led_colors()
    assert app.ran == [["ledblinky", "colors", *sent, "--apply"]]


@pytest.mark.parametrize("values, sent", [
    ({"_uc_color_var": "Red"}, ["unify", "--color", "Red"]), (RANDOM, ["randomize", "--every-wheel"])])
def test_gui_every_wheel_leaves_out_the_picked_game(monkeypatch, values, sent):
    app = _gui_app(monkeypatch, _uc_every_var=True, _uc_game_var="Some Game (USA)", **values)
    app._run_led_colors()
    assert app.ran == [["ledblinky", "colors", *sent]]


@pytest.mark.parametrize("values, action", [
    ({}, "_run_led_colors"), (RANDOM, "_run_led_colors"), ({}, "_run_admin_leds"),
    ({"_fd_every_var": False}, "_run_fill_defaults")])
def test_gui_with_no_system_changes_nothing(monkeypatch, values, action):
    """No system in the command means every wheel."""
    app = _fill_app(monkeypatch, _uc_system_var="", **values)
    app._led_ingame_vars["exit"].set("Off")
    getattr(app, action)()
    assert app.ran == [] and "Every wheel" in app.flashed[0]


@pytest.mark.parametrize("answer", [True, False])
@pytest.mark.parametrize("values, asks, sent", [
    ({"_uc_every_var": True}, ["every wheel: 7 games on 3 wheels.", "4 games with"], ["unify", "--color", "White"]),
    ({}, ["on the Super Nintendo Entertainment System wheel: 3 games."],
     ["unify", "--color", "White", "--system", SNES]),
    ({**RANDOM, "_uc_every_var": True}, ["6 games on 3 wheels will get new random colors"],
     ["randomize", "--every-wheel"]),
    ({**RANDOM, "_uc_system_var": "MAME"}, ["2 games on the MAME wheel"], ["randomize", "--system", "MAME"]),
])
def test_gui_asks_before_it_recolors_every_game(monkeypatch, config, values, asks, sent, answer):
    """One click recolored every game, hand-made colors and all."""
    app = _gui_app(monkeypatch, _global_apply_var=True, **values)
    asked = _ask_with(monkeypatch, app, config, answer)
    app._run_led_colors()
    assert len(asked) == 1 and all(text in asked[0] for text in asks), asked
    assert app.ran == ([["ledblinky", "colors", *sent, "--apply"]] if answer else [])


def test_gui_only_previews_when_it_cant_count_the_games(monkeypatch):
    app = _gui_app(monkeypatch, _uc_every_var=True, _global_apply_var=True, **RANDOM)
    app._run_background = lambda work, done, failed: failed(OSError("locked"))
    app._run_led_colors()
    assert app.ran == [["ledblinky", "colors", "randomize", "--every-wheel"]]


def _ask_with(monkeypatch, app, config, answer):
    """Count in the same thread, and answer the question; returns the questions."""
    from types import SimpleNamespace

    from spindoctor import gui
    asked = []
    monkeypatch.setattr(gui, "load_config", lambda: config)
    app._run_background = lambda work, done, failed: done(work())
    app.messagebox = SimpleNamespace(askyesno=lambda title, text: asked.append(text) or answer)
    return asked


def test_gui_sets_the_buttons_of_one_game(monkeypatch):
    app = _gui_app(monkeypatch, _uc_game_var="Some Game (USA)", _led_ingame_add_missing_var=True,
                   _global_apply_var=True)
    app._led_ingame_vars["exit"].set("Off")
    app._led_ingame_vars["pause"].set("Red")
    app._led_ingame_off_vars["lmouse"].set("On")
    app._run_admin_leds()
    assert app.ran == [["ledblinky", "admin-leds", "set", "--exit", "off", "--pause", "Red", "--lmouse-on",
                        "--system", SNES, "--game", "Some Game (USA)", "--add-missing", "--apply"]]


@pytest.mark.parametrize("answer", [True, False])
def test_gui_asks_before_it_sets_the_buttons_of_every_wheel(monkeypatch, config, answer):
    app = _gui_app(monkeypatch, _uc_every_var=True, _global_apply_var=True)
    asked = _ask_with(monkeypatch, app, config, answer)
    app._led_ingame_vars["exit"].set("Off")
    app._led_ingame_off_vars["lmouse"].set("Off")
    app._run_admin_leds()
    assert len(asked) == 1 and "Every game on every wheel gets: Exit off, Left mouse off." in asked[0]
    assert app.ran == ([["ledblinky", "admin-leds", "set", "--exit", "off", "--lmouse-off", "--apply"]]
                       if answer else [])


# A number the form can't use must stop the run: it used to be dropped, and every
# game was recolored with another number.

@pytest.mark.parametrize("seed", ["abc", "1.5", "12 34"])
def test_gui_randomize_refuses_a_bad_seed(monkeypatch, seed):
    app = _gui_app(monkeypatch, _rz_seed_var=seed, _global_apply_var=True, **RANDOM)
    app._run_led_colors()
    assert app.ran == [] and "Seed" in app.flashed[0]


@pytest.mark.parametrize("seed, options", [("", []), ("-7", ["--seed", "-7"])])
def test_gui_randomize_with_a_good_seed(monkeypatch, seed, options):
    app = _gui_app(monkeypatch, _rz_seed_var=seed, **RANDOM)
    app._run_led_colors()
    assert app.ran == [["ledblinky", "colors", "randomize", "--system", SNES, *options]] and not app.flashed


def _fill_app(monkeypatch, **values):
    fields = {"_fd_color_var": "White", "_fd_buttons_var": "6", "_fd_players_var": "1",
              "_fd_admin_buttons_var": "0", "_fd_admin_color_var": "White", "_fd_every_var": True,
              "_fd_override_uniform_var": False, "_fd_no_add_keys_var": False}
    return _gui_app(monkeypatch, **{**fields, **values})


@pytest.mark.parametrize("field, value, label", [
    ("_fd_buttons_var", "eight", "Buttons"), ("_fd_buttons_var", "9", "Buttons"),
    ("_fd_players_var", "2.0", "Players"), ("_fd_players_var", "5", "Players"),
    ("_fd_admin_buttons_var", "-1", "Admin buttons"), ("_fd_admin_buttons_var", "x", "Admin buttons"),
])
def test_gui_fill_defaults_refuses_a_bad_number(monkeypatch, field, value, label):
    app = _fill_app(monkeypatch, **{field: value})
    app._run_fill_defaults()
    assert app.ran == [] and app.flashed[0].startswith(label) and value in app.flashed[0]


def test_gui_fill_defaults_with_good_numbers(monkeypatch):
    app = _fill_app(monkeypatch, _fd_buttons_var="8", _fd_players_var="2", _fd_admin_buttons_var="")
    app._run_fill_defaults()
    assert app.ran == [["ledblinky", "fill-defaults", "--buttons", "8", "--players", "2"]] and not app.flashed


@pytest.mark.parametrize("system, game, text, attention", [
    (SNES, "Other Game (USA)", "Now: Green, Blue, and White. Exit Plum, Pause Amber, Select off "
                               f"(the same as {SNES})", False),
    (SNES, "", "Now: Blue, Green, Red, and White. Exit Plum, Pause Amber, Select off. 1 game has colors of its own",
     False),
    ("MAME", "oldgame", "Now: color codes from an old version, which LEDBlinky can't read. Convert old colors, "
                        "under Repairs, turns them into names.", True),
    ("Colecovision", "", "Now: no colors are set for this system yet. Set up lights, below, adds them.", False),
])
def test_gui_says_which_colors_are_set_now(config, system, game, text, attention):
    from spindoctor import gui
    assert gui._SpinDoctorGUI._read_led_now(config, system, game) == (text, attention)
