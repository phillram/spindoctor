"""LEDBlinky synthesis and INI parsing tests."""
from __future__ import annotations
from tests.helpers import encode_legacy_text as _encode_legacy_text

from spindoctor.config import Config

import re
import textwrap
import types

import pytest

from spindoctor import ledblinky
from spindoctor.ledblinky import (
    COLOR_RGB_NAME,
    COLORS_INI_NAME,
    CONTROLS_INI_NAME,
    CONTROLS_XML_NAME,
    _patch_admin_buttons_in_text,
    parse_ini_sections,
    parse_listxml,
    sync_player_colors,
    synth_colors_section,
    synth_controls_section,
)


SAMPLE_LISTXML = textwrap.dedent("""\
    <?xml version="1.0"?>
    <mame>
      <machine name="1942">
        <description>1942 (Capcom)</description>
        <input players="2" coins="2">
          <control type="joy" player="1" buttons="2" ways="8"/>
          <control type="joy" player="2" buttons="2" ways="8"/>
        </input>
      </machine>
      <machine name="pacman">
        <description>Pac-Man</description>
        <input players="2" coins="2">
          <control type="joy" player="1" buttons="0" ways="4"/>
        </input>
      </machine>
      <machine name="bios0">
        <description>BIOS</description>
      </machine>
    </mame>
""").encode("utf-8")


def test_parse_listxml_basic():
    info = parse_listxml(SAMPLE_LISTXML)
    assert "1942" in info
    assert info["1942"].num_players == 2
    assert info["1942"].num_buttons == 2
    assert info["1942"].has_input is True
    # Non-input machines are present but have_input=False.
    assert info["bios0"].has_input is False


# HBMAME 0.160 / MESS 0.160 (<game>), and MAME 0.165 (<machine>): the button
# count is on <input>, controls name no player. Shortened from real dumps.
OLD_GAME_LISTXML = b"""<?xml version="1.0"?>
<mame build="0.160 (Mar 26 2015)" debug="no" mameconfig="10">
	<game name="androdud" sourcefile="dec0.c" cloneof="baddudes">
		<description>Android Dudes</description>
		<input players="2" buttons="2" coins="2">
			<control type="joy" ways="8"/>
		</input>
	</game>
</mame>"""

OLD_MACHINE_LISTXML = b"""<?xml version="1.0"?>
<mame build="0.165 (Aug 26 2015)" debug="no" mameconfig="10">
	<machine name="gtfore06" sourcefile="iteagle.c">
		<description>Golden Tee Fore! 2006 Complete</description>
		<input players="1" buttons="3" coins="1">
			<control type="trackball" minimum="0" maximum="255"/>
		</input>
	</machine>
	<machine name="buttonsonly">
		<description>No controls listed</description>
		<input players="2" buttons="1" coins="2"/>
	</machine>
</mame>"""


def test_parse_listxml_reads_builds_before_0162():
    info = parse_listxml(OLD_GAME_LISTXML)["androdud"]
    assert (info.num_players, info.num_buttons, info.cloneof) == (2, 2, "baddudes")
    body = "\n".join(synth_controls_section(info).lines)
    for line in ("P1_BUTTON2=1", "P1_JOYSTICK=1", "P2_BUTTON2=1", "P2_JOYSTICK=1"):
        assert line in body
    assert "P1_BUTTON3=1" not in body


def test_parse_listxml_reads_the_button_count_on_input():
    info = parse_listxml(OLD_MACHINE_LISTXML)
    assert info["gtfore06"].num_buttons == 3 and info["gtfore06"].control_types == ["trackball"]
    body = "\n".join(synth_controls_section(info["gtfore06"]).lines)
    assert "P1_BUTTON3=1" in body and "P2_" not in body and "JOYSTICK" not in body
    body = "\n".join(synth_controls_section(info["buttonsonly"]).lines)
    assert "P1_BUTTON1=1" in body and "P2_BUTTON1=1" in body


# Every kind of element parse_listxml skips, as MAME writes them: a slot both
# empty and with options, DIP switches with conditions, a device with children,
# a description with an escaped "<" and a name like an element's.
SKIPPED_PARTS_LISTXML = b"""<?xml version="1.0"?>
<!DOCTYPE mame [
<!ELEMENT mame (machine+)>
<!ATTLIST rom name CDATA #REQUIRED>
]>
<mame build="0.237">
	<machine name="rom" sourcefile="x.cpp" cloneof="slot">
		<description>A &lt;rom&gt; &amp; &lt;slot/&gt; game</description>
		<year>1990</year>
		<manufacturer>Maker</manufacturer>
		<biosset name="bios" description="BIOS"/>
		<rom name="a.bin" size="1" crc="00000000"/>
		<disk name="d" sha1="0"/>
		<device_ref name="z80"/>
		<chip type="cpu" tag="maincpu" name="Z80" clock="1"/>
		<display tag="screen" type="raster" rotate="0"/>
		<sound channels="1"/>
		<slot name="empty"/>
		<input players="2" coins="2">
			<control type="joy" player="1" buttons="3" ways="8"/>
			<control type="joy" player="2" buttons="3" ways="8"/>
		</input>
		<dipswitch name="Lives" tag="DSW" mask="3">
			<diplocation name="SW1" number="1"/>
			<dipvalue name="3" value="3" default="yes"/>
			<dipvalue name="5" value="1"><condition tag="DSW" mask="4" relation="eq" value="4"/></dipvalue>
		</dipswitch>
		<configuration name="Region" tag="CFG" mask="1"><confsetting name="World" value="0"/></configuration>
		<port tag=":IN0"><analog mask="1"/></port>
		<slot name="cart"><slotoption name="std" devname="std" default="yes"/></slot>
		<device type="cartridge" tag="cart"><instance name="cartridge" briefname="cart"/><extension name="bin"/></device>
		<softwarelist tag="sl" name="carts" status="original"/>
		<ramoption name="64K" default="1">65536</ramoption>
		<feature type="sound" status="imperfect"/>
		<adjuster name="Volume" default="50"/>
		<sample name="shot"/>
		<driver status="good" emulation="good"/>
	</machine>
	<machine name="slot" sourcefile="x.cpp">
		<description>Second</description>
		<slot name="a"/>
		<input players="1" buttons="2"><control type="paddle"/></input>
	</machine>
</mame>
"""


def _parse_whole(data: bytes, monkeypatch) -> dict:
    """parse_listxml as before it picked out what it reads."""
    with monkeypatch.context() as m:
        m.setattr(ledblinky, "_listxml_read_parts", lambda b: b)
        return parse_listxml(data)


def test_parse_listxml_gives_the_same_with_the_unread_parts_skipped(monkeypatch):
    import xml.etree.ElementTree as ET

    # Parses as it is (no fallback to the whole file), with only what is read left.
    tags = {el.tag for el in ET.fromstring(ledblinky._listxml_read_parts(SKIPPED_PARTS_LISTXML)).iter()}
    assert tags == {"mame", "machine", "description", "input", "control"}
    fast = parse_listxml(SKIPPED_PARTS_LISTXML)
    assert fast == _parse_whole(SKIPPED_PARTS_LISTXML, monkeypatch)
    assert sorted(fast) == ["rom", "slot"]
    assert fast["rom"].description == "A <rom> & <slot/> game"
    assert (fast["rom"].num_players, fast["rom"].num_buttons, fast["rom"].cloneof) == (2, 3, "slot")
    assert fast["slot"].control_types == ["paddle"] and fast["slot"].num_buttons == 2
    for listxml in (OLD_GAME_LISTXML, OLD_MACHINE_LISTXML, SAMPLE_LISTXML):
        data = listxml.encode("utf-8") if isinstance(listxml, str) else listxml
        assert parse_listxml(data) == _parse_whole(data, monkeypatch)


def test_parse_listxml_reads_the_whole_file_when_the_parts_dont_parse(monkeypatch):
    # ">" may stand unescaped in an attribute: the picked-out tag is cut short,
    # so the file is parsed as written.
    import xml.etree.ElementTree as ET

    data = SKIPPED_PARTS_LISTXML.replace(b'<machine name="slot"', b'<machine name="slot" romof="a>b"')
    with pytest.raises(ET.ParseError):
        ET.fromstring(ledblinky._listxml_read_parts(data))
    assert parse_listxml(data) == _parse_whole(data, monkeypatch)
    assert sorted(parse_listxml(data)) == ["rom", "slot"]


def test_parse_listxml_reports_a_broken_file_as_before():
    warnings: list = []
    assert parse_listxml(b"<mame><machine name='x'><rom name='a'/>", warnings=warnings) == {}
    assert warnings and "Could not parse MAME -listxml output" in warnings[0]


def test_synth_controls_emits_buttons_and_joystick():
    """controls.ini sections must use LedBlinky runtime key names.

    LedBlinky treats every unrecognized key as a literal control identifier.
    Keys like P1_NUMBUTTONS or P1_CONTROLS are not recognized and silently
    replace the real button names, breaking LED mapping at game launch.
    """
    info = parse_listxml(SAMPLE_LISTXML)["1942"]
    section = synth_controls_section(info)
    body = "\n".join(section.lines)
    assert "numPlayers=2" in body
    assert "alternating=0" in body
    # Buttons and joystick must use LedBlinky's runtime key names
    assert "P1_BUTTON1=1" in body
    assert "P1_BUTTON2=1" in body
    assert "P1_JOYSTICK=1" in body
    assert "P1_START=1" in body
    assert "P1_COIN=1" in body
    # P2 must also be present for a 2-player game
    assert "P2_BUTTON1=1" in body
    assert "P2_JOYSTICK=1" in body
    assert "P2_START=1" in body
    assert "P2_COIN=1" in body
    # Old metadata-style keys must NOT appear
    assert "P1_NUMBUTTONS" not in body
    assert "P1_CONTROLS" not in body
    assert "JOYSTICK_8WAY" not in body


def test_synth_colors_uses_palette():
    info = parse_listxml(SAMPLE_LISTXML)["1942"]
    palette = {"button1": "AAAAAA", "button2": "BBBBBB", "joystick": "CCCCCC"}
    section = synth_colors_section(info, palette)
    body = "\n".join(section.lines)
    assert "ledcolor1=AAAAAA" in body
    assert "ledcolor2=BBBBBB" in body
    assert "joystick=CCCCCC" in body


def test_each_color_is_matched_to_a_name_once(monkeypatch):
    named = [ledblinky.ColorEntry("Red", 48, 0, 0), ledblinky.ColorEntry("Blue", 0, 0, 48)]
    matched = []
    real = ledblinky._nearest_color_name
    monkeypatch.setattr(ledblinky, "_nearest_color_name",
                        lambda color, palette: matched.append(color) or real(color, palette=palette))
    info = parse_listxml(SAMPLE_LISTXML)["1942"]
    palette = {"button1": "FF0000", "button2": "0000F0", "joystick": "FF0000"}
    name_color = ledblinky._color_namer(named)
    for _ in range(100):
        section = synth_colors_section(info, palette, named_palette=named, name_color=name_color)
        assert {"P1_BUTTON1=Red", "P1_BUTTON2=Blue", "P1_JOYSTICK=Red"} <= set(section.lines)
    assert sorted(matched) == ["0000F0", "FF0000"]
    assert section.lines == synth_colors_section(info, palette, named_palette=named).lines


def test_parse_ini_sections_preserves_lines(tmp_path):
    src = tmp_path / "controls.ini"
    src.write_text(
        textwrap.dedent("""\
            [foo]
            description=Foo
            ; user comment
            P1_NUMBUTTONS=3

            [bar]
            description=Bar
        """),
        encoding="utf-8",
    )
    sections = parse_ini_sections(src)
    assert set(sections.keys()) == {"foo", "bar"}
    foo_body = "\n".join(sections["foo"].lines)
    assert "; user comment" in foo_body
    assert "P1_NUMBUTTONS=3" in foo_body


def test_run_mame_listxml_hides_console_window(monkeypatch):
    """``run_mame_listxml`` must pass ``CREATE_NO_WINDOW`` to ``subprocess.run``.

    A full MAME ``-listxml`` dump takes 10-30 seconds on a hot ROM
    set; without ``CREATE_NO_WINDOW`` the cabinet owner stares at a
    black ``cmd`` window for that whole time every time they run
    ``audit`` from the GUI. The flag is harmless on non-Windows
    (Python's ``subprocess`` ignores it).
    """
    captured: dict = {}

    class _FakeProc:
        returncode = 0
        stdout = b"<mame></mame>"
        stderr = b""

    def fake_run(_args, **kwargs):
        captured.update(kwargs)
        return _FakeProc()

    # Pretend we're on Windows so ``_CREATE_NO_WINDOW`` resolves to
    # the real flag value instead of 0 on the host CI runner.
    monkeypatch.setattr(ledblinky, "_CREATE_NO_WINDOW", 0x08000000)
    monkeypatch.setattr(ledblinky.subprocess, "run", fake_run)
    out = ledblinky.run_mame_listxml("mame")
    assert out == b"<mame></mame>"
    # 0x08000000 == CREATE_NO_WINDOW. Assert the literal value so a
    # refactor that accidentally drops the kwarg fails loudly.
    assert captured.get("creationflags") == 0x08000000


# ─── _patch_admin_buttons_in_text ─────────────────────────────────────────────


def test_patch_admin_buttons_adds_missing_keys():
    """All specified button keys are added when none exist in a section."""
    text = "[galaga]\nP1_BUTTON1=White\nP1_BUTTON2=White\n\n"
    new_text, names = _patch_admin_buttons_in_text(text, admin_player=3,
                                                    button_colors=["Red", "Blue"])
    assert len(names) == 1
    assert "P3_BUTTON1=Red" in new_text
    assert "P3_BUTTON2=Blue" in new_text
    # Existing keys must be untouched
    assert "P1_BUTTON1=White" in new_text


def test_patch_admin_buttons_updates_existing_keys():
    """Existing admin button keys are updated to new values."""
    text = "[galaga]\nP3_BUTTON1=White\nP3_BUTTON2=White\n"
    new_text, names = _patch_admin_buttons_in_text(text, admin_player=3,
                                                    button_colors=["Red", "Green"])
    assert len(names) == 1
    assert "P3_BUTTON1=Red" in new_text
    assert "P3_BUTTON2=Green" in new_text
    assert "P3_BUTTON1=White" not in new_text
    assert "P3_BUTTON2=White" not in new_text


def test_patch_admin_buttons_no_change_when_same():
    """Sections where all values already match are not counted as updated."""
    text = "[galaga]\nP3_BUTTON1=Red\nP3_BUTTON2=Blue\n"
    new_text, names = _patch_admin_buttons_in_text(text, admin_player=3,
                                                    button_colors=["Red", "Blue"])
    assert len(names) == 0  # nothing changed
    assert new_text == text


def test_patch_admin_buttons_multiple_sections():
    """Every section receives the admin button keys."""
    text = textwrap.dedent("""\
        [galaga]
        P1_BUTTON1=White

        [pacman]
        P1_BUTTON1=Blue
    """)
    _, names = _patch_admin_buttons_in_text(text, admin_player=3,
                                             button_colors=["Green"])
    assert len(names) == 2


def test_patch_admin_buttons_does_not_touch_other_players():
    """Only P{admin_player}_BUTTON* keys are written; other keys untouched."""
    text = "[galaga]\nP1_BUTTON1=White\nP2_BUTTON1=Yellow\nP4_BUTTON1=Purple\n"
    new_text, _ = _patch_admin_buttons_in_text(text, admin_player=3,
                                               button_colors=["Red"])
    assert "P1_BUTTON1=White" in new_text
    assert "P2_BUTTON1=Yellow" in new_text
    assert "P4_BUTTON1=Purple" in new_text
    assert "P3_BUTTON1=Red" in new_text


def test_patch_admin_buttons_empty_sections():
    """Empty input text with no sections returns zero count and empty text."""
    text = ""
    new_text, names = _patch_admin_buttons_in_text(text, admin_player=3,
                                                    button_colors=["Red"])
    assert len(names) == 0
    assert new_text == ""


def test_patch_admin_buttons_partial_existing():
    """When only some button keys exist they are updated; missing ones are added."""
    text = "[galaga]\nP3_BUTTON1=White\n"
    new_text, names = _patch_admin_buttons_in_text(text, admin_player=3,
                                                    button_colors=["Red", "Blue", "Green"])
    assert len(names) == 1
    assert "P3_BUTTON1=Red" in new_text    # updated
    assert "P3_BUTTON2=Blue" in new_text   # added
    assert "P3_BUTTON3=Green" in new_text  # added


def test_patch_admin_buttons_different_player_slots():
    """Admin player slot is respected; other slot keys are not touched."""
    text = "[game]\nP2_BUTTON1=White\n"
    new_text, names = _patch_admin_buttons_in_text(text, admin_player=2,
                                                    button_colors=["Red"])
    assert len(names) == 1
    assert "P2_BUTTON1=Red" in new_text

    # Using player=5 on the same text adds P5 and leaves P2 alone
    text2 = "[game]\nP2_BUTTON1=White\n"
    new_text2, names2 = _patch_admin_buttons_in_text(text2, admin_player=5,
                                                      button_colors=["Green"])
    assert len(names2) == 1
    assert "P2_BUTTON1=White" in new_text2
    assert "P5_BUTTON1=Green" in new_text2


# ─── scale_colors_brightness (integration via Color-RGB.ini temp file) ───────


_SHADES = "; mine\r\n[Colors]\r\nWhite=48,48,48\r\nGray=24,24,24\r\nDarkRed=21,0,0\r\nOff=0,0,0\r\n"


@pytest.fixture
def shades(tmp_path):
    """A palette with shades of its own, and ``scale(pct)`` for it."""
    path = tmp_path / COLOR_RGB_NAME
    path.write_bytes(_SHADES.encode())
    cfg = Config(ledblinky_dir=str(tmp_path))
    return types.SimpleNamespace(
        cfg=cfg, path=path,
        scale=lambda pct: ledblinky.scale_colors_brightness(cfg, pct, dry_run=False, backup=False),
        colors=lambda: {e.name: (e.r, e.g, e.b) for e in ledblinky.parse_color_rgb_ini(path)[1]})


@pytest.mark.parametrize("steps", [[100], [50, 100], [50, 10, 100], [0, 30, 0, 100]])
def test_full_brightness_is_the_colors_as_they_were(shades, steps):
    """100% turned Gray into White, and nothing came back after 0%."""
    for pct in steps:
        shades.scale(pct)
    assert shades.path.read_bytes() == _SHADES.encode()


def test_full_brightness_tells_two_colors_of_one_name_apart(shades):
    """An earlier rename could leave two Reds."""
    twice = _SHADES.replace("DarkRed", "white")
    shades.path.write_bytes(twice.encode())
    shades.scale(50)
    shades.scale(100)
    assert shades.path.read_bytes() == twice.encode()


def test_brightness_is_a_share_of_the_original_color(shades):
    for pct in (100, 10, 50):
        shades.scale(pct)
    assert shades.colors() == {"White": (24, 24, 24), "Gray": (12, 12, 12), "DarkRed": (10, 0, 0), "Off": (0, 0, 0)}


def test_a_color_edited_while_dimmed_is_its_own_original(shades):
    shades.scale(50)
    shades.path.write_bytes(shades.path.read_bytes().replace(b"Gray=12,12,12", b"Gray=7,8,9"))
    ledblinky.apply_color_rename(shades.cfg, "DarkRed", "Wine", dry_run=False, backup=False)
    ledblinky.apply_color_rename(shades.cfg, "White", "White", 24, 24, 24, dry_run=False, backup=False)
    shades.scale(100)
    assert shades.colors() == {"White": (24, 24, 24), "Gray": (7, 8, 9), "Wine": (21, 0, 0), "Off": (0, 0, 0)}


@pytest.mark.parametrize("before", [[], [100], [10, 100]])
def test_a_palette_put_back_from_an_earlier_level_is_still_dimmed(shades, before):
    """Only the last two values were kept, so an older backup's colors became the originals."""
    shades.scale(50)
    backup = shades.path.read_bytes()
    for pct in (10, *before, 30):
        shades.scale(pct)
    shades.path.write_bytes(_SHADES.encode())
    shades.scale(20)
    shades.path.write_bytes(backup)
    shades.scale(100)
    assert shades.path.read_bytes() == _SHADES.encode()


def test_a_new_color_isnt_taken_for_an_earlier_one_of_its_name(shades):
    shades.scale(50)
    for old, new in (("DarkRed", "Wine"), ("Gray", "Fog")):
        ledblinky.apply_color_rename(shades.cfg, old, new, dry_run=False, backup=False)
    ledblinky.add_color(shades.cfg, "DarkRed", 10, 0, 0, dry_run=False, backup=False)
    ledblinky.add_color(shades.cfg, "Silver", 12, 12, 12, dry_run=False, backup=False)
    ledblinky.apply_color_rename(shades.cfg, "Silver", "Gray", dry_run=False, backup=False)
    shades.scale(100)
    assert shades.colors() == {"White": (48, 48, 48), "Fog": (24, 24, 24), "Wine": (21, 0, 0), "Off": (0, 0, 0),
                               "DarkRed": (10, 0, 0), "Gray": (12, 12, 12)}


def test_brightness_changes_nothing_when_the_originals_cant_be_kept(shades, monkeypatch):
    def full(*args):
        raise OSError("no room")
    with monkeypatch.context() as patch:
        patch.setattr(ledblinky, "_write_brightness_record", full)
        with pytest.raises(OSError):
            shades.scale(50)
    assert shades.path.read_bytes() == _SHADES.encode()

    shades.scale(50)
    dimmed = shades.path.read_bytes()
    (shades.path.parent / ledblinky.BRIGHTNESS_RECORD).write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match=ledblinky.BRIGHTNESS_RECORD):
        shades.scale(10)
    assert shades.path.read_bytes() == dimmed


def test_brightness_that_couldnt_be_saved_can_be_tried_again(shades, monkeypatch):
    """The record is ahead of the palette then, which still has the value before."""
    def locked(*args, **kwargs):
        raise OSError("in use")
    shades.scale(50)
    with monkeypatch.context() as patch:
        patch.setattr(ledblinky, "write_color_rgb_ini", locked)
        with pytest.raises(OSError):
            shades.scale(10)
    shades.scale(100)
    assert shades.path.read_bytes() == _SHADES.encode()


def test_scale_brightness_50_percent(tmp_path, monkeypatch):
    """At 50 %, dominant channel = 24 for all non-black colors."""
    import types
    from spindoctor.ledblinky import scale_colors_brightness, COLOR_RGB_NAME

    color_rgb = tmp_path / COLOR_RGB_NAME
    color_rgb.write_text(
        "[Colors]\nWhite=48,48,48\nRed=48,0,0\nOff=0,0,0\n",
        encoding="utf-8",
    )

    cfg = types.SimpleNamespace(ledblinky_dir=str(tmp_path), backup_dir="",
                                backup_before_modify=False)
    scale_colors_brightness(cfg, scale_pct=50, dry_run=False, backup=False)

    text = color_rgb.read_text(encoding="utf-8")
    assert "White=24,24,24" in text
    assert "Red=24,0,0" in text
    assert "Off=0,0,0" in text


def test_scale_brightness_dry_run_does_not_write(tmp_path):
    """Dry-run must not modify Color-RGB.ini."""
    import types
    from spindoctor.ledblinky import scale_colors_brightness, COLOR_RGB_NAME

    color_rgb = tmp_path / COLOR_RGB_NAME
    original = "[Colors]\nWhite=48,48,48\n"
    color_rgb.write_text(original, encoding="utf-8")

    cfg = types.SimpleNamespace(ledblinky_dir=str(tmp_path), backup_dir="",
                                backup_before_modify=False)
    result = scale_colors_brightness(cfg, scale_pct=10, dry_run=True, backup=False)

    assert result.dry_run is True
    assert color_rgb.read_text(encoding="utf-8") == original


# ─── patch_admin_button_colors (integration) ─────────────────────────────────


def test_patch_admin_button_colors_writes_all_sections(tmp_path):
    """patch_admin_button_colors updates every section in Colors.ini."""
    import types
    from spindoctor.ledblinky import (
        patch_admin_button_colors, COLOR_RGB_NAME,
    )

    # Minimal Color-RGB.ini so color validation passes
    color_rgb = tmp_path / COLOR_RGB_NAME
    color_rgb.write_text("[Colors]\nRed=48,0,0\nBlue=0,0,48\nWhite=48,48,48\n",
                         encoding="utf-8")

    colors_ini = tmp_path / "Colors.ini"
    colors_ini.write_text(
        "[galaga]\nP1_BUTTON1=White\n\n[pacman]\nP1_BUTTON1=White\n",
        encoding="utf-8",
    )

    cfg = types.SimpleNamespace(ledblinky_dir=str(tmp_path), backup_dir="",
                                backup_before_modify=False)
    result = patch_admin_button_colors(
        cfg,
        button_colors=["Red", "Blue"],
        admin_player=3,
        dry_run=False,
        backup=False,
    )

    assert result.sections_updated == 2
    text = colors_ini.read_text(encoding="utf-8")
    assert text.count("P3_BUTTON1=Red") == 2
    assert text.count("P3_BUTTON2=Blue") == 2
    # Existing entries must be untouched
    assert "P1_BUTTON1=White" in text


def test_patch_admin_button_colors_dry_run(tmp_path):
    """Dry-run must not write to Colors.ini."""
    import types
    from spindoctor.ledblinky import patch_admin_button_colors, COLOR_RGB_NAME

    color_rgb = tmp_path / COLOR_RGB_NAME
    color_rgb.write_text("[Colors]\nRed=48,0,0\n", encoding="utf-8")

    colors_ini = tmp_path / "Colors.ini"
    original = "[galaga]\nP1_BUTTON1=White\n"
    colors_ini.write_text(original, encoding="utf-8")

    cfg = types.SimpleNamespace(ledblinky_dir=str(tmp_path), backup_dir="",
                                backup_before_modify=False)
    result = patch_admin_button_colors(
        cfg, button_colors=["Red"], admin_player=3, dry_run=True, backup=False,
    )

    assert result.dry_run is True
    assert colors_ini.read_text(encoding="utf-8") == original


def test_patch_admin_button_colors_validates_colors(tmp_path):
    """Unknown color names raise ValueError."""
    import types
    import pytest
    from spindoctor.ledblinky import patch_admin_button_colors, COLOR_RGB_NAME

    color_rgb = tmp_path / COLOR_RGB_NAME
    color_rgb.write_text("[Colors]\nRed=48,0,0\n", encoding="utf-8")

    colors_ini = tmp_path / "Colors.ini"
    colors_ini.write_text("[galaga]\nP1_BUTTON1=White\n", encoding="utf-8")

    cfg = types.SimpleNamespace(ledblinky_dir=str(tmp_path), backup_dir="",
                                backup_before_modify=False)
    with pytest.raises(ValueError, match="Unknown color"):
        patch_admin_button_colors(
            cfg, button_colors=["NotAColor"], admin_player=3, dry_run=True,
        )


# ── _uniform_section_color ─────────────────────────────────────────────────────

@pytest.mark.parametrize("lines, expected", [
    # All button keys share one color → that color.
    pytest.param([
        "P1_BUTTON1=White\n",
        "P1_BUTTON2=White\n",
        "P1_JOYSTICK=White\n",
        "P1_START=White\n",
        "P1_COIN=White\n",
    ], "White", id="single-color-uniform"),
    # Mixed colors → None.
    pytest.param([
        "P1_BUTTON1=Blue\n",
        "P1_BUTTON2=Orange\n",
        "P1_START=White\n",
    ], None, id="mixed-colors"),
    # P1 and P2 all the same color → uniform.
    pytest.param([
        "P1_BUTTON1=Red\n",
        "P1_BUTTON2=Red\n",
        "P2_BUTTON1=Red\n",
        "P2_BUTTON2=Red\n",
    ], "Red", id="two-players-uniform"),
    # P1=Red but P2=Green → mixed → None.
    pytest.param([
        "P1_BUTTON1=Red\n",
        "P2_BUTTON1=Green\n",
    ], None, id="two-players-mixed-across"),
    # No P*_BUTTON keys → None (can't determine uniformity).
    pytest.param([
        "ledcolor1=FF0000\n",
        "ledcolor2=00FF00\n",
    ], None, id="no-player-keys"),
    # Empty section body → None.
    pytest.param([], None, id="empty"),
    # Non-button lines (blank, comments, hex entries) don't count.
    pytest.param([
        "\n",
        "; this is a comment\n",
        "P1_BUTTON1=Blue\n",
        "P1_BUTTON2=Blue\n",
    ], "Blue", id="ignores-non-player-lines"),
])
def test_uniform_section_color(lines, expected):
    from spindoctor.ledblinky import _uniform_section_color
    assert _uniform_section_color(lines) == expected


# ── _rewrite_section_body ──────────────────────────────────────────────────────

def test_rewrite_section_body_replaces_values():
    """Existing key values are replaced with new_color."""
    from spindoctor.ledblinky import _rewrite_section_body
    lines = ["P1_BUTTON1=Red\n", "P1_BUTTON2=Red\n"]
    out = _rewrite_section_body(lines, "White", n_players=1, n_buttons=2,
                                admin_player=2, admin_buttons=0,
                                admin_color="White", no_add_keys=True)
    assert "P1_BUTTON1=White\n" in out
    assert "P1_BUTTON2=White\n" in out


def test_rewrite_section_body_no_add_keys_adds_nothing():
    """With no_add_keys=True, no new keys are inserted."""
    from spindoctor.ledblinky import _rewrite_section_body
    lines = ["P1_BUTTON1=Red\n", "P1_BUTTON2=Red\n"]
    out = _rewrite_section_body(lines, "White", n_players=1, n_buttons=6,
                                admin_player=2, admin_buttons=0,
                                admin_color="White", no_add_keys=True)
    keys = [l.split("=")[0] for l in out if "=" in l]
    assert keys == ["P1_BUTTON1", "P1_BUTTON2"]


def test_rewrite_section_body_adds_missing_keys():
    """With no_add_keys=False, missing keys are added."""
    from spindoctor.ledblinky import _rewrite_section_body
    lines = ["P1_BUTTON1=Red\n", "P1_BUTTON2=Red\n"]
    out = _rewrite_section_body(lines, "White", n_players=1, n_buttons=3,
                                admin_player=2, admin_buttons=0,
                                admin_color="White", no_add_keys=False)
    out_text = "".join(out)
    assert "P1_BUTTON3=White" in out_text
    assert "P1_JOYSTICK=White" in out_text
    assert "P1_START=White" in out_text
    assert "P1_COIN=White" in out_text


def test_rewrite_section_body_admin_color():
    """Admin player gets admin_color, not new_color."""
    from spindoctor.ledblinky import _rewrite_section_body
    lines = [
        "P1_BUTTON1=Red\n",
        "P3_BUTTON1=Red\n",
    ]
    out = _rewrite_section_body(lines, "White", n_players=1, n_buttons=1,
                                admin_player=3, admin_buttons=1,
                                admin_color="Green", no_add_keys=True)
    out_text = "".join(out)
    assert "P1_BUTTON1=White" in out_text
    assert "P3_BUTTON1=Green" in out_text


# ── fill_default_colors with override_uniform ──────────────────────────────────

def _make_cfg(tmp_path):
    import types
    cfg = types.SimpleNamespace(
        ledblinky_dir=str(tmp_path),
        databases_dir=str(tmp_path / "Databases"),
        hyperspin_dir=str(tmp_path),
        roms_dir=str(tmp_path / "Roms"),
        backup_dir="",
        backup_before_modify=False,
    )
    (tmp_path / "Roms").mkdir(exist_ok=True)
    return cfg


def _write_db(tmp_path, system, roms):
    """Create a minimal HyperSpin database XML."""
    db_dir = tmp_path / "Databases" / system
    db_dir.mkdir(parents=True, exist_ok=True)
    entries = "".join(f'  <game name="{r}"><description>{r}</description></game>\n' for r in roms)
    (db_dir / f"{system}.xml").write_text(
        f'<?xml version="1.0"?><menu>{entries}</menu>', encoding="utf-8"
    )


def test_fill_default_override_uniform_replaces_same_color(tmp_path):
    """Sections where all buttons share one color are rewritten with new color."""
    from spindoctor.ledblinky import fill_default_colors
    cfg = _make_cfg(tmp_path)
    _write_db(tmp_path, "Arcade", ["pacman", "galaga"])

    colors_ini = tmp_path / "Colors.ini"
    colors_ini.write_text(
        "[pacman]\nP1_BUTTON1=Red\nP1_BUTTON2=Red\n\n"
        "[galaga]\nP1_BUTTON1=Blue\nP1_BUTTON2=Orange\n\n",
        encoding="utf-8",
    )

    result = fill_default_colors(
        cfg, default_color="White", n_buttons=2, n_players=1,
        override_uniform=True, no_add_keys=True, dry_run=False, backup=False,
    )

    text = colors_ini.read_text(encoding="utf-8")
    # pacman was uniform (all Red) → overridden to White
    assert "P1_BUTTON1=White" in text
    assert result.roms_overridden == 1
    # galaga was mixed → left untouched
    assert "P1_BUTTON2=Orange" in text
    assert result.roms_skipped_mixed == 1


def test_fill_default_override_uniform_dry_run_no_write(tmp_path):
    """Dry-run does not modify Colors.ini even with override_uniform."""
    from spindoctor.ledblinky import fill_default_colors
    cfg = _make_cfg(tmp_path)
    _write_db(tmp_path, "Arcade", ["pacman"])

    original = "[pacman]\nP1_BUTTON1=Red\nP1_BUTTON2=Red\n"
    colors_ini = tmp_path / "Colors.ini"
    colors_ini.write_text(original, encoding="utf-8")

    result = fill_default_colors(
        cfg, default_color="White", n_buttons=2, n_players=1,
        override_uniform=True, dry_run=True, backup=False,
    )

    assert colors_ini.read_text(encoding="utf-8") == original
    assert result.dry_run is True
    assert result.roms_overridden == 1  # detected but not written


def test_fill_default_no_add_keys_preserves_key_count(tmp_path):
    """no_add_keys=True: overriding a 2-button section stays at 2 buttons."""
    from spindoctor.ledblinky import fill_default_colors
    cfg = _make_cfg(tmp_path)
    _write_db(tmp_path, "Arcade", ["pacman"])

    colors_ini = tmp_path / "Colors.ini"
    colors_ini.write_text("[pacman]\nP1_BUTTON1=Red\nP1_BUTTON2=Red\n",
                          encoding="utf-8")

    fill_default_colors(
        cfg, default_color="White", n_buttons=6, n_players=1,
        override_uniform=True, no_add_keys=True, dry_run=False, backup=False,
    )

    text = colors_ini.read_text(encoding="utf-8")
    # Should NOT have added BUTTON3–BUTTON6 or JOYSTICK/START/COIN
    assert "P1_BUTTON3" not in text
    assert "P1_JOYSTICK" not in text
    assert "P1_BUTTON1=White" in text
    assert "P1_BUTTON2=White" in text


def test_fill_default_add_keys_extends_section(tmp_path):
    """no_add_keys=False (default): missing keys are added when overriding."""
    from spindoctor.ledblinky import fill_default_colors
    cfg = _make_cfg(tmp_path)
    _write_db(tmp_path, "Arcade", ["pacman"])

    colors_ini = tmp_path / "Colors.ini"
    colors_ini.write_text("[pacman]\nP1_BUTTON1=Red\nP1_BUTTON2=Red\n",
                          encoding="utf-8")

    fill_default_colors(
        cfg, default_color="White", n_buttons=3, n_players=1,
        override_uniform=True, no_add_keys=False, dry_run=False, backup=False,
    )

    text = colors_ini.read_text(encoding="utf-8")
    assert "P1_BUTTON3=White" in text
    assert "P1_JOYSTICK=White" in text


def test_fill_default_new_entries_still_added_alongside_overrides(tmp_path):
    """fill_default_colors adds NEW entries AND applies overrides in one pass."""
    from spindoctor.ledblinky import fill_default_colors
    cfg = _make_cfg(tmp_path)
    _write_db(tmp_path, "Arcade", ["pacman", "newgame"])

    colors_ini = tmp_path / "Colors.ini"
    colors_ini.write_text("[pacman]\nP1_BUTTON1=Red\nP1_BUTTON2=Red\n\n",
                          encoding="utf-8")

    result = fill_default_colors(
        cfg, default_color="White", n_buttons=2, n_players=1,
        override_uniform=True, no_add_keys=True, dry_run=False, backup=False,
    )

    text = colors_ini.read_text(encoding="utf-8")
    assert result.roms_added == 1       # newgame added
    assert result.roms_overridden == 1  # pacman overridden
    assert "[newgame]" in text
    assert "P1_BUTTON1=White" in text   # both pacman override and newgame entry


# ─── randomize_entry_colors (integration) ────────────────────────────────────


def test_randomize_entry_colors_updates_all_sections(tmp_path):
    """Every section with player keys gets new colors."""
    import types
    from spindoctor.ledblinky import randomize_entry_colors, COLOR_RGB_NAME

    (tmp_path / COLOR_RGB_NAME).write_text(
        "[Colors]\nRed=48,0,0\nBlue=0,0,48\nGreen=0,48,0\n",
        encoding="utf-8",
    )
    colors_ini = tmp_path / "Colors.ini"
    original = (
        "[pacman]\nP1_BUTTON1=White\nP1_COIN=White\n\n"
        "[galaga]\nP1_BUTTON1=White\nP1_START=White\n"
    )
    colors_ini.write_text(original, encoding="utf-8")

    cfg = types.SimpleNamespace(ledblinky_dir=str(tmp_path), backup_dir="",
                                backup_before_modify=False)
    result = randomize_entry_colors(cfg, dry_run=False, backup=False, seed=1)

    assert result.dry_run is False
    assert result.sections_updated == 2
    assert result.sections_skipped == 0
    assert result.palette_size == 3

    text = colors_ini.read_text(encoding="utf-8")
    # Keys must still be present
    assert "P1_BUTTON1=" in text
    assert "P1_COIN=" in text
    assert "P1_START=" in text
    # Original color "White" must be gone (replaced)
    assert "=White" not in text


def test_randomize_keeps_dark_buttons_dark_and_layouts_apart(tmp_path):
    """Buttons turned off lit up, and a layout with several colors became one."""
    (tmp_path / COLOR_RGB_NAME).write_text(
        "[Colors]\nBlack=5,5,5\nOff=0,0,0\nRed=48,0,0\nBlue=0,0,48\nGreen=0,48,0\n", encoding="utf-8")
    dark = "[allDark]\nP1_BUTTON1=Black\nP1_START=0,0,0\n"
    sf2 = ("[sf2]\nP1_BUTTON1 = Red\nP1_BUTTON2=Yellow\nP1_BUTTON3=red\nP1_BUTTON4=Black\nP1_BUTTON5=\n"
           "P2_BUTTON2=Yellow\nP1_START=White\nP1_COIN=Off\nledcolor9=Red\n")
    (tmp_path / "Colors.ini").write_text(dark + sf2, encoding="utf-8")
    drawn = set()
    for seed in range(12):
        (tmp_path / "Colors.ini").write_text(dark + sf2, encoding="utf-8")
        result = ledblinky.randomize_entry_colors(Config(ledblinky_dir=str(tmp_path)), dry_run=False,
                                                  backup=False, seed=seed)
        text = (tmp_path / "Colors.ini").read_text(encoding="utf-8")
        new = dict(re.split(r" ?= ?", line) for line in text.split("[sf2]\n")[1].splitlines())
        drawn.update(new[k] for k in ("P1_BUTTON1", "P1_BUTTON2", "P1_START"))
        assert text.startswith(dark) and result.sections_updated == 1 and result.kept_dark == 4
        assert new["P1_BUTTON1"] == new["P1_BUTTON3"] != new["P1_BUTTON2"] == new["P2_BUTTON2"]
        assert (new["P1_BUTTON4"], new["P1_BUTTON5"], new["P1_COIN"], new["ledcolor9"]) == ("Black", "", "Off", "Red")
    assert drawn == {"Red", "Blue", "Green"}


def test_randomize_entry_colors_dry_run_does_not_write(tmp_path):
    """Dry-run leaves Colors.ini unchanged."""
    import types
    from spindoctor.ledblinky import randomize_entry_colors, COLOR_RGB_NAME

    (tmp_path / COLOR_RGB_NAME).write_text(
        "[Colors]\nRed=48,0,0\nBlue=0,0,48\n",
        encoding="utf-8",
    )
    colors_ini = tmp_path / "Colors.ini"
    original = "[pacman]\nP1_BUTTON1=White\n"
    colors_ini.write_text(original, encoding="utf-8")

    cfg = types.SimpleNamespace(ledblinky_dir=str(tmp_path), backup_dir="",
                                backup_before_modify=False)
    result = randomize_entry_colors(cfg, dry_run=True, backup=False, seed=99)

    assert result.dry_run is True
    assert result.sections_updated == 1  # detected but not written
    assert colors_ini.read_text(encoding="utf-8") == original


def test_randomize_entry_colors_reproducible_with_seed(tmp_path):
    """The same seed applied twice produces identical Colors.ini output."""
    import types
    from spindoctor.ledblinky import randomize_entry_colors, COLOR_RGB_NAME

    palette = "[Colors]\nRed=48,0,0\nBlue=0,0,48\nGreen=0,48,0\nYellow=48,48,0\n"
    (tmp_path / COLOR_RGB_NAME).write_text(palette, encoding="utf-8")

    original = (
        "[pacman]\nP1_BUTTON1=White\nP1_COIN=White\n\n"
        "[galaga]\nP1_BUTTON1=White\n\n"
        "[mspacman]\nP1_BUTTON1=White\nP1_START=White\n"
    )

    # First run
    colors_ini = tmp_path / "Colors.ini"
    colors_ini.write_text(original, encoding="utf-8")
    cfg = types.SimpleNamespace(ledblinky_dir=str(tmp_path), backup_dir="",
                                backup_before_modify=False)
    randomize_entry_colors(cfg, dry_run=False, backup=False, seed=42)
    text_first = colors_ini.read_text(encoding="utf-8")

    # Second run with same seed
    colors_ini.write_text(original, encoding="utf-8")
    randomize_entry_colors(cfg, dry_run=False, backup=False, seed=42)
    text_second = colors_ini.read_text(encoding="utf-8")

    assert text_first == text_second


def test_randomize_entry_colors_skips_sections_without_player_keys(tmp_path):
    """Sections with no P*_BUTTON*/JOYSTICK/COIN/START keys are counted as skipped."""
    import types
    from spindoctor.ledblinky import randomize_entry_colors, COLOR_RGB_NAME

    (tmp_path / COLOR_RGB_NAME).write_text(
        "[Colors]\nRed=48,0,0\n",
        encoding="utf-8",
    )
    colors_ini = tmp_path / "Colors.ini"
    colors_ini.write_text(
        "[no_keys_game]\nSomeOtherKey=value\n",
        encoding="utf-8",
    )

    cfg = types.SimpleNamespace(ledblinky_dir=str(tmp_path), backup_dir="",
                                backup_before_modify=False)
    result = randomize_entry_colors(cfg, dry_run=False, backup=False, seed=0)

    assert result.sections_updated == 0
    assert result.sections_skipped == 1


def test_randomize_entry_colors_never_assigns_black(tmp_path):
    """Off/black colors (all channels 0) are never chosen."""
    import types
    from spindoctor.ledblinky import randomize_entry_colors, COLOR_RGB_NAME

    # Palette with one real color and one off/black entry
    (tmp_path / COLOR_RGB_NAME).write_text(
        "[Colors]\nRed=48,0,0\nOff=0,0,0\n",
        encoding="utf-8",
    )
    colors_ini = tmp_path / "Colors.ini"
    # Many sections so statistically we'd hit black if it were in the pool
    sections = "\n".join(
        f"[game{i}]\nP1_BUTTON1=White\nP1_COIN=White\n"
        for i in range(20)
    )
    colors_ini.write_text(sections, encoding="utf-8")

    cfg = types.SimpleNamespace(ledblinky_dir=str(tmp_path), backup_dir="",
                                backup_before_modify=False)
    randomize_entry_colors(cfg, dry_run=False, backup=False)

    text = colors_ini.read_text(encoding="utf-8")
    assert "=Off" not in text
    assert "=Red" in text  # Red must have been chosen for all games


# ── sync_player_colors ────────────────────────────────────────────────────────

def _write_sync_fixtures(tmp_path, controls_text: str, colors_text: str):
    """Write controls.ini and colors.ini to tmp_path and return a minimal config."""
    import types
    (tmp_path / "controls.ini").write_text(controls_text, encoding="utf-8")
    (tmp_path / "Colors.ini").write_text(colors_text, encoding="utf-8")
    return types.SimpleNamespace(
        ledblinky_dir=str(tmp_path),
        backup_dir="",
        backup_before_modify=False,
    )


def test_sync_players_adds_missing_p2_keys(tmp_path):
    """P2 keys present in controls.ini but absent from Colors.ini are added."""
    controls = (
        "[005]\n"
        "numPlayers=2\n"
        "alternating=0\n"
        "P1_BUTTON1=1\nP1_JOYSTICK=1\nP1_START=1\nP1_COIN=1\n"
        "P2_BUTTON1=1\nP2_JOYSTICK=1\nP2_START=1\nP2_COIN=1\n"
    )
    colors = (
        "[005]\n"
        "P1_BUTTON1=Red\nP1_JOYSTICK=White\nP1_START=White\nP1_COIN=Orange\n"
    )
    cfg = _write_sync_fixtures(tmp_path, controls, colors)

    result = sync_player_colors(cfg, dry_run=False, backup=False)

    assert result.roms_updated == 1
    assert result.keys_added == 4  # P2_BUTTON1, P2_JOYSTICK, P2_START, P2_COIN
    text = (tmp_path / "Colors.ini").read_text(encoding="utf-8")
    assert "P2_BUTTON1=Red" in text
    assert "P2_JOYSTICK=White" in text
    assert "P2_START=White" in text
    assert "P2_COIN=Orange" in text
    # P1 keys must still be present and unchanged
    assert "P1_BUTTON1=Red" in text


def test_sync_players_mirrors_p1_color_per_key(tmp_path):
    """Each P2 key gets the same color as the matching P1 key, not a uniform color."""
    controls = (
        "[mygame]\n"
        "P1_BUTTON1=1\nP1_BUTTON2=1\nP2_BUTTON1=1\nP2_BUTTON2=1\n"
    )
    colors = (
        "[mygame]\n"
        "P1_BUTTON1=Red\nP1_BUTTON2=Blue\n"
    )
    cfg = _write_sync_fixtures(tmp_path, controls, colors)
    sync_player_colors(cfg, dry_run=False, backup=False)

    text = (tmp_path / "Colors.ini").read_text(encoding="utf-8")
    assert "P2_BUTTON1=Red" in text
    assert "P2_BUTTON2=Blue" in text


def test_sync_players_does_not_overwrite_existing_p2_keys(tmp_path):
    """Keys already present in Colors.ini for P2 are left untouched
    (default override=False behavior)."""
    controls = (
        "[mygame]\n"
        "P1_BUTTON1=1\nP2_BUTTON1=1\n"
    )
    colors = (
        "[mygame]\n"
        "P1_BUTTON1=Red\nP2_BUTTON1=Green\n"
    )
    cfg = _write_sync_fixtures(tmp_path, controls, colors)
    result = sync_player_colors(cfg, dry_run=False, backup=False)

    assert result.roms_updated == 0
    assert result.keys_added == 0
    assert result.keys_overwritten == 0
    text = (tmp_path / "Colors.ini").read_text(encoding="utf-8")
    assert "P2_BUTTON1=Green" in text  # original value preserved


def test_sync_players_skips_key_when_p1_color_absent(tmp_path):
    """If P1_KEY is not in Colors.ini, no Pn_KEY is added (nothing to mirror)."""
    controls = (
        "[mygame]\n"
        "P1_JOYSTICK=1\nP2_JOYSTICK=1\n"
    )
    # Colors.ini only has a button entry — no P1_JOYSTICK to mirror from
    colors = (
        "[mygame]\n"
        "P1_BUTTON1=Red\n"
    )
    cfg = _write_sync_fixtures(tmp_path, controls, colors)
    result = sync_player_colors(cfg, dry_run=False, backup=False)

    assert result.roms_updated == 0
    text = (tmp_path / "Colors.ini").read_text(encoding="utf-8")
    assert "P2_JOYSTICK" not in text


def test_sync_players_skips_roms_without_controls_ini_entry(tmp_path):
    """ROMs that have no controls.ini entry are counted as skipped."""
    controls = "[othergame]\nP1_BUTTON1=1\nP2_BUTTON1=1\n"
    colors = "[mygame]\nP1_BUTTON1=Red\n"
    cfg = _write_sync_fixtures(tmp_path, controls, colors)
    result = sync_player_colors(cfg, dry_run=False, backup=False)

    assert result.roms_updated == 0
    assert result.roms_skipped_no_controls == 1


def test_sync_players_dry_run_does_not_write(tmp_path):
    """Dry-run must not modify Colors.ini."""
    controls = "[005]\nP1_BUTTON1=1\nP2_BUTTON1=1\n"
    colors = "[005]\nP1_BUTTON1=Red\n"
    cfg = _write_sync_fixtures(tmp_path, controls, colors)
    original = (tmp_path / "Colors.ini").read_text(encoding="utf-8")

    result = sync_player_colors(cfg, dry_run=True, backup=False)

    assert result.dry_run is True
    assert result.roms_updated == 1  # would update
    assert (tmp_path / "Colors.ini").read_text(encoding="utf-8") == original


def test_sync_players_multiple_roms(tmp_path):
    """All ROMs with missing player keys are updated in one pass."""
    controls = (
        "[005]\nP1_BUTTON1=1\nP2_BUTTON1=1\n"
        "[1942]\nP1_BUTTON1=1\nP1_BUTTON2=1\nP2_BUTTON1=1\nP2_BUTTON2=1\n"
        "[pacman]\nP1_JOYSTICK=1\n"  # single-player — no P2 keys
    )
    colors = (
        "[005]\nP1_BUTTON1=Red\n"
        "[1942]\nP1_BUTTON1=Blue\nP1_BUTTON2=Yellow\n"
        "[pacman]\nP1_JOYSTICK=White\n"
    )
    cfg = _write_sync_fixtures(tmp_path, controls, colors)
    result = sync_player_colors(cfg, dry_run=False, backup=False)

    assert result.roms_updated == 2
    assert result.keys_added == 3  # 1 for 005, 2 for 1942
    text = (tmp_path / "Colors.ini").read_text(encoding="utf-8")
    assert "P2_BUTTON1=Red" in text    # 005
    assert "P2_BUTTON1=Blue" in text   # 1942
    assert "P2_BUTTON2=Yellow" in text  # 1942
    # pacman: single-player — no P2 keys in controls.ini so counted as no-controls-entry
    assert result.roms_skipped_no_controls >= 1


def test_sync_players_case_insensitive_rom_matching(tmp_path):
    """ROM name matching between controls.ini and Colors.ini is case-insensitive."""
    controls = "[MyCabinetGame]\nP1_BUTTON1=1\nP2_BUTTON1=1\n"
    colors = "[mycabinetgame]\nP1_BUTTON1=Purple\n"
    cfg = _write_sync_fixtures(tmp_path, controls, colors)
    result = sync_player_colors(cfg, dry_run=False, backup=False)

    assert result.roms_updated == 1
    text = (tmp_path / "Colors.ini").read_text(encoding="utf-8")
    assert "P2_BUTTON1=Purple" in text


def test_sync_players_p3_p4_support(tmp_path):
    """P3 and P4 keys in controls.ini are mirrored just like P2 keys."""
    controls = (
        "[4player]\n"
        "numPlayers=4\n"
        "P1_BUTTON1=1\nP1_JOYSTICK=1\n"
        "P2_BUTTON1=1\nP2_JOYSTICK=1\n"
        "P3_BUTTON1=1\nP3_JOYSTICK=1\n"
        "P4_BUTTON1=1\nP4_JOYSTICK=1\n"
    )
    colors = "[4player]\nP1_BUTTON1=Red\nP1_JOYSTICK=White\n"
    cfg = _write_sync_fixtures(tmp_path, controls, colors)

    result = sync_player_colors(cfg, dry_run=False, backup=False)

    assert result.roms_updated == 1
    assert result.keys_added == 6  # P2/P3/P4 × BUTTON1+JOYSTICK
    text = (tmp_path / "Colors.ini").read_text(encoding="utf-8")
    for player in ("P2", "P3", "P4"):
        assert f"{player}_BUTTON1=Red" in text
        assert f"{player}_JOYSTICK=White" in text
    # P1 keys untouched
    assert "P1_BUTTON1=Red" in text


def test_sync_players_override_replaces_existing_keys(tmp_path):
    """With override=True, existing P2+ entries are replaced with P1-mirrored color."""
    controls = "[mygame]\nP1_BUTTON1=1\nP2_BUTTON1=1\n"
    colors = "[mygame]\nP1_BUTTON1=Red\nP2_BUTTON1=Green\n"
    cfg = _write_sync_fixtures(tmp_path, controls, colors)

    result = sync_player_colors(cfg, dry_run=False, backup=False, override=True)

    assert result.roms_updated == 1
    assert result.keys_added == 0
    assert result.keys_overwritten == 1
    text = (tmp_path / "Colors.ini").read_text(encoding="utf-8")
    assert "P2_BUTTON1=Red" in text   # replaced with P1 color
    assert "P2_BUTTON1=Green" not in text


def test_sync_players_override_does_not_affect_p1(tmp_path):
    """override=True never modifies P1 entries — only P2+ are touched."""
    controls = "[mygame]\nP1_BUTTON1=1\nP2_BUTTON1=1\n"
    colors = "[mygame]\nP1_BUTTON1=Blue\nP2_BUTTON1=Green\n"
    cfg = _write_sync_fixtures(tmp_path, controls, colors)

    sync_player_colors(cfg, dry_run=False, backup=False, override=True)

    text = (tmp_path / "Colors.ini").read_text(encoding="utf-8")
    assert "P1_BUTTON1=Blue" in text  # P1 unchanged


# ─── Colors.ini with no newline after its last line ───────────────────────────

@pytest.mark.parametrize("newline", ["\r\n", "\n"])
@pytest.mark.parametrize("last", [["P1_BUTTON1=White"], ["P1_BUTTON1=White", "; mine"]])
@pytest.mark.parametrize("command, added", [
    ("admin-buttons set", ["P3_BUTTON1=Red", "P3_BUTTON2=Blue"]),
    ("sync-players", ["P2_BUTTON1=White"]),
    ("fill-defaults", ["P1_JOYSTICK=White", "P1_START=White", "P1_COIN=White"]),
])
def test_colors_ini_keys_go_after_an_unended_last_line(tmp_path, command, added, last, newline):
    """The first key added was glued onto the file's last line, which lost both."""
    cfg = _make_cfg(tmp_path)
    _write_db(tmp_path, "Arcade", ["galaga"])
    colors = tmp_path / "Colors.ini"
    # Two [galaga] sections: LEDBlinky may read either.
    colors.write_bytes(newline.join(["[galaga]", "P1_BUTTON1=White", "", "[galaga]", *last]).encode())
    (tmp_path / "Controls.ini").write_text("[galaga]\nP1_BUTTON1=1\nP2_BUTTON1=1\n", encoding="utf-8")
    if command == "admin-buttons set":
        ledblinky.patch_admin_button_colors(cfg, ["Red", "Blue"], dry_run=False, backup=False)
    elif command == "sync-players":
        sync_player_colors(cfg, dry_run=False, backup=False)
    else:
        ledblinky.fill_default_colors(cfg, n_buttons=1, override_uniform=True, dry_run=False, backup=False)

    want = ["[galaga]", "P1_BUTTON1=White", *added, "", "[galaga]", *last, *added, ""]
    assert colors.read_bytes().decode().split(newline) == want


# ─── filename constant casing regression tests ────────────────────────────────
# LedBlinky is a Windows application whose filenames have specific mixed-case
# spellings.  Linux CI uses a case-sensitive filesystem, so even one wrong
# character silently breaks every path lookup (e.g. "colors.ini" vs
# "Colors.ini" are different files on Linux).  These tests lock the exact
# casing of every filename constant so a future typo fails immediately in CI
# rather than only on the user's Windows cabinet.

def test_filename_constants_exact_casing():
    """Filename constants must match LedBlinky's own mixed-case spelling exactly."""
    assert COLORS_INI_NAME   == "Colors.ini",           "Must be capital-C 'Colors.ini'"
    assert CONTROLS_INI_NAME == "controls.ini",          "Must be all-lowercase 'controls.ini'"
    assert CONTROLS_XML_NAME == "LEDBlinkyControls.xml", "Must be 'LEDBlinkyControls.xml'"
    assert COLOR_RGB_NAME    == "Color-RGB.ini",         "Must be 'Color-RGB.ini'"


# ─── patch_ledblinky_settings / read_ledblinky_settings_keys tests ────────────

_SETTINGS_INI_SAMPLE = """\
[VersionInfo]
Major=8

[GameOptions]
LightGameControls=1
GamePlayLWAFile=<Random>

[FEOptions]
FE=hyperspin
FELWAFile=slowfadeupdown.lwax
FEScreenSaverLWAFile=slowfadeupdown.lwax
FEStartLWAFile=<Random>
"""


def _make_settings_cfg(tmp_path, content=_SETTINGS_INI_SAMPLE):
    (tmp_path / "Settings.ini").write_text(content, encoding="utf-8")
    (tmp_path / "lwa").mkdir()
    for name in ("slowfadeupdown.lwax", "Active.lwa", "Saver.lwa", "New.lwa", "My Screen Saver.lwa"):
        (tmp_path / "lwa" / name).touch()
    return types.SimpleNamespace(ledblinky_dir=str(tmp_path), backup_dir="")


# ── read_ledblinky_settings_keys ──────────────────────────────────────────────

def test_read_settings_keys_returns_current_values(tmp_path):
    """All three patchable keys are read from their respective sections."""
    cfg = _make_settings_cfg(tmp_path)
    result = ledblinky.read_ledblinky_settings_keys(cfg)
    assert result["FELWAFile"] == "slowfadeupdown.lwax"
    assert result["FEScreenSaverLWAFile"] == "slowfadeupdown.lwax"
    assert result["GamePlayLWAFile"] == "<Random>"


def test_read_settings_keys_empty_when_no_dir():
    """Returns empty dict when ledblinky_dir is not configured."""
    cfg = types.SimpleNamespace(ledblinky_dir="", backup_dir="")
    assert ledblinky.read_ledblinky_settings_keys(cfg) == {}


def test_read_settings_keys_empty_when_file_missing(tmp_path):
    """Returns empty dict when Settings.ini does not exist."""
    cfg = types.SimpleNamespace(ledblinky_dir=str(tmp_path), backup_dir="")
    assert ledblinky.read_ledblinky_settings_keys(cfg) == {}


def test_read_settings_keys_empty_string_values(tmp_path):
    """Keys present but set to empty string are returned as empty strings, not omitted."""
    content = "[FEOptions]\nFELWAFile=\nFEScreenSaverLWAFile=\n[GameOptions]\nGamePlayLWAFile=\n"
    cfg = _make_settings_cfg(tmp_path, content)
    result = ledblinky.read_ledblinky_settings_keys(cfg)
    assert result["FELWAFile"] == ""
    assert result["FEScreenSaverLWAFile"] == ""
    assert result["GamePlayLWAFile"] == ""


def test_read_settings_keys_absent_key_not_in_result(tmp_path):
    """A key that is absent from the file is absent from the result dict (not empty string)."""
    content = "[FEOptions]\nFELWAFile=slowfadeupdown.lwax\n[GameOptions]\nGamePlayLWAFile=\n"
    cfg = _make_settings_cfg(tmp_path, content)
    result = ledblinky.read_ledblinky_settings_keys(cfg)
    assert "FEScreenSaverLWAFile" not in result
    assert result["FELWAFile"] == "slowfadeupdown.lwax"


# ── patch_ledblinky_settings ──────────────────────────────────────────────────

def test_patch_settings_fe_lwa_file(tmp_path):
    """fe_lwa_file changes FELWAFile and writes the file."""
    cfg = _make_settings_cfg(tmp_path)
    result = ledblinky.patch_ledblinky_settings(
        cfg,
        fe_lwa_file="Active.lwa",
        game_play_lwa_file="<Random>",  # keep GamePlayLWAFile unchanged
        dry_run=False,
        backup=False,
    )
    assert any("FELWAFile" in c for c in result.changes)
    text = (tmp_path / "Settings.ini").read_text(encoding="utf-8")
    assert "FELWAFile=Active.lwa" in text


def test_patch_settings_fe_lwa_none_leaves_key_unchanged(tmp_path):
    """fe_lwa_file=None does not touch FELWAFile."""
    cfg = _make_settings_cfg(tmp_path)
    result = ledblinky.patch_ledblinky_settings(
        cfg,
        fe_lwa_file=None,
        game_play_lwa_file="<Random>",
        dry_run=False,
        backup=False,
    )
    assert not any("FELWAFile" in c for c in result.changes)
    text = (tmp_path / "Settings.ini").read_text(encoding="utf-8")
    assert "FELWAFile=slowfadeupdown.lwax" in text


def test_patch_settings_ss_lwa_file(tmp_path):
    """ss_lwa_file changes FEScreenSaverLWAFile and writes the file."""
    cfg = _make_settings_cfg(tmp_path)
    result = ledblinky.patch_ledblinky_settings(
        cfg,
        ss_lwa_file="My Screen Saver.lwa",
        game_play_lwa_file="<Random>",
        dry_run=False,
        backup=False,
    )
    assert any("FEScreenSaverLWAFile" in c for c in result.changes)
    text = (tmp_path / "Settings.ini").read_text(encoding="utf-8")
    assert "FEScreenSaverLWAFile=My Screen Saver.lwa" in text


def test_patch_settings_ss_lwa_empty_string_silences(tmp_path):
    """ss_lwa_file='' writes an empty value to silence the screen saver animation."""
    cfg = _make_settings_cfg(tmp_path)
    ledblinky.patch_ledblinky_settings(
        cfg,
        ss_lwa_file="",
        game_play_lwa_file="<Random>",
        dry_run=False,
        backup=False,
    )
    text = (tmp_path / "Settings.ini").read_text(encoding="utf-8")
    assert "FEScreenSaverLWAFile=\n" in text


def test_patch_settings_ss_lwa_none_leaves_key_unchanged(tmp_path):
    """ss_lwa_file=None does not touch FEScreenSaverLWAFile."""
    cfg = _make_settings_cfg(tmp_path)
    result = ledblinky.patch_ledblinky_settings(
        cfg,
        ss_lwa_file=None,
        game_play_lwa_file="<Random>",
        dry_run=False,
        backup=False,
    )
    assert not any("FEScreenSaverLWAFile" in c for c in result.changes)
    text = (tmp_path / "Settings.ini").read_text(encoding="utf-8")
    assert "FEScreenSaverLWAFile=slowfadeupdown.lwax" in text


def test_patch_settings_fe_and_ss_together(tmp_path):
    """fe_lwa_file and ss_lwa_file can be changed in the same call."""
    cfg = _make_settings_cfg(tmp_path)
    ledblinky.patch_ledblinky_settings(
        cfg,
        fe_lwa_file="Active.lwa",
        ss_lwa_file="Saver.lwa",
        game_play_lwa_file="<Random>",
        dry_run=False,
        backup=False,
    )
    text = (tmp_path / "Settings.ini").read_text(encoding="utf-8")
    assert "FELWAFile=Active.lwa" in text
    assert "FEScreenSaverLWAFile=Saver.lwa" in text


def test_patch_settings_game_play_lwa_file(tmp_path):
    """game_play_lwa_file changes GamePlayLWAFile and writes the file."""
    cfg = _make_settings_cfg(tmp_path)
    result = ledblinky.patch_ledblinky_settings(
        cfg,
        game_play_lwa_file="",
        dry_run=False,
        backup=False,
    )
    assert any("GamePlayLWAFile" in c for c in result.changes)
    text = (tmp_path / "Settings.ini").read_text(encoding="utf-8")
    assert "GamePlayLWAFile=\n" in text


def test_patch_settings_dry_run_does_not_write(tmp_path):
    """dry_run=True detects changes but does not modify Settings.ini."""
    cfg = _make_settings_cfg(tmp_path)
    original = (tmp_path / "Settings.ini").read_text(encoding="utf-8")
    result = ledblinky.patch_ledblinky_settings(
        cfg,
        ss_lwa_file="New.lwa",
        game_play_lwa_file="",
        dry_run=True,
        backup=False,
    )
    assert result.changes  # changes detected
    assert result.dry_run is True
    assert (tmp_path / "Settings.ini").read_text(encoding="utf-8") == original


def test_patch_settings_no_changes_when_values_match(tmp_path):
    """Returns empty changes list when all requested values already match."""
    cfg = _make_settings_cfg(tmp_path)
    result = ledblinky.patch_ledblinky_settings(
        cfg,
        fe_lwa_file="slowfadeupdown.lwax",
        ss_lwa_file="slowfadeupdown.lwax",
        game_play_lwa_file="<Random>",
        dry_run=False,
        backup=False,
    )
    assert result.changes == []


def test_patch_settings_leaves_the_settings_it_wasnt_given(tmp_path):
    """Setting one animation cleared the in-game one."""
    cfg = _make_settings_cfg(tmp_path)
    ledblinky.patch_ledblinky_settings(cfg, fe_lwa_file="Active.lwa", dry_run=False, backup=False)
    assert (tmp_path / "Settings.ini").read_text(encoding="utf-8") == _SETTINGS_INI_SAMPLE.replace(
        "FELWAFile=slowfadeupdown.lwax", "FELWAFile=Active.lwa", 1)


@pytest.mark.parametrize("args, game", [
    (["--fe-lwa", "Active.lwa"], "<Random>"),
    (["--ss-lwa", "", "--game-lwa", "Active.lwa"], "Active.lwa"),
    ([], ""),          # on its own the command still stops the in-game flashing
])
def test_patch_settings_command_writes_only_what_it_is_given(tmp_path, monkeypatch, args, game):
    from click.testing import CliRunner

    from spindoctor import cli
    _make_settings_cfg(tmp_path)
    monkeypatch.setattr(cli, "_checked_cfg", lambda: Config(ledblinky_dir=str(tmp_path)))
    result = CliRunner().invoke(cli.cli, ["ledblinky", "patch-settings", *args, "--apply", "--no-backup"])
    assert result.exit_code == 0, result.output
    assert f"GamePlayLWAFile={game}\n" in (tmp_path / "Settings.ini").read_text(encoding="utf-8")


@pytest.mark.parametrize("name", ["Gone.lwa", "lwa\\Active.lwa", "../Active.lwa", "Active"])
def test_patch_settings_refuses_an_animation_that_isnt_there(tmp_path, name):
    cfg = _make_settings_cfg(tmp_path)
    with pytest.raises(ValueError, match="no animation"):
        ledblinky.patch_ledblinky_settings(cfg, ss_lwa_file=name, dry_run=False, backup=False)
    assert (tmp_path / "Settings.ini").read_text(encoding="utf-8") == _SETTINGS_INI_SAMPLE


def test_patch_settings_says_which_setting_is_missing(tmp_path, monkeypatch):
    """It said "No changes needed" for a setting the file doesn't have."""
    from click.testing import CliRunner

    from spindoctor import cli
    _make_settings_cfg(tmp_path, _SETTINGS_INI_SAMPLE.replace("FEScreenSaverLWAFile=slowfadeupdown.lwax\n", ""))
    monkeypatch.setattr(cli, "_checked_cfg", lambda: Config(ledblinky_dir=str(tmp_path)))
    result = CliRunner().invoke(cli.cli, [
        "ledblinky", "patch-settings", "--fe-lwa", "active.lwa", "--ss-lwa", "Saver.lwa", "--apply", "--no-backup"])
    output = " ".join(result.output.split())
    assert result.exit_code == 1
    assert "No changes needed" not in output and "FEScreenSaverLWAFile isn't in this file" in output
    assert "FELWAFile=Active.lwa\n" in (tmp_path / "Settings.ini").read_text(encoding="utf-8")


def test_replace_color_in_colors_ini_handles_backslash_in_new_name(tmp_path):
    """A new color name containing a backslash must be written literally.

    Interpolating it into the re.subn *replacement* string treated the
    backslash as a regex backreference and raised `re.error: bad escape \\U`
    (the Windows-path pitfall from docs/cabinet-architecture-reference.md).
    """
    ini = tmp_path / COLORS_INI_NAME
    ini.write_text("key1=Blue\n", encoding="utf-8")
    new_text, count = ledblinky._replace_color_in_colors_ini(
        ini, "Blue", r"C:\Users\New"
    )
    assert count == 1
    assert "key1=C:\\Users\\New" in new_text


def test_replace_color_in_controls_xml_handles_backslash_in_new_name(tmp_path):
    xml = tmp_path / CONTROLS_XML_NAME
    xml.write_text('<port color="Blue"/>', encoding="utf-8")
    new_text, count = ledblinky._replace_color_in_controls_xml(
        xml, "Blue", r"C:\Users\New"
    )
    assert count == 1
    assert r'color="C:\Users\New"' in new_text


# ── inspect-rom log-file resolution ───────────────────────────────────────────

def test_inspect_rom_finds_real_ledblinky_log(tmp_path):
    """The live cabinet's log is 'LEDBlinky.log', not 'LEDBlinkyLog.txt' —
    inspect_rom must locate it (this was silently reported 'not found')."""
    from spindoctor.ledblinky import inspect_rom
    from spindoctor.config import Config
    (tmp_path / "LEDBlinky.log").write_text("[log]\n", encoding="utf-8")
    result = inspect_rom(Config(ledblinky_dir=str(tmp_path)), "metroid")
    assert result["log_path"] == tmp_path / "LEDBlinky.log"
    assert not any("log not found" in w.lower() for w in result["warnings"])


def test_inspect_rom_still_finds_legacy_txt_log(tmp_path):
    from spindoctor.ledblinky import inspect_rom
    from spindoctor.config import Config
    (tmp_path / "LEDBlinkyLog.txt").write_text("[log]\n", encoding="utf-8")
    result = inspect_rom(Config(ledblinky_dir=str(tmp_path)), "metroid")
    assert result["log_path"] == tmp_path / "LEDBlinkyLog.txt"


def test_inspect_rom_guesses_dot_log_when_absent(tmp_path):
    from spindoctor.ledblinky import inspect_rom
    from spindoctor.config import Config
    result = inspect_rom(Config(ledblinky_dir=str(tmp_path)), "metroid")
    # No log present → guessed path uses the current filename + a clear warning.
    assert result["log_path"] == tmp_path / "LEDBlinky.log"
    assert any("log not found" in w.lower() for w in result["warnings"])


LEGACY_ENCODINGS = ("utf-8", "utf-8-sig", "cp1252", "utf-16", "utf-16-be")


@pytest.mark.parametrize("encoding", LEGACY_ENCODINGS)
def test_settings_edit_preserves_encoding_bom_newlines_and_comments(tmp_path, encoding):
    path = tmp_path / "Settings.ini"
    text = "; café\r\n[GameOptions]\r\nGamePlayLWAFile=Random.lwa\r\n\r\n[Other]\r\nx=1"
    path.write_bytes(_encode_legacy_text(text, encoding))
    ledblinky.patch_ledblinky_settings(Config(ledblinky_dir=str(tmp_path)), game_play_lwa_file="",
                                       dry_run=False, backup=False)
    assert path.read_bytes() == _encode_legacy_text(text.replace("=Random.lwa", "="), encoding)


@pytest.mark.parametrize("encoding", LEGACY_ENCODINGS)
def test_color_rename_preserves_palette_comments_and_unrelated_sections(tmp_path, encoding):
    palette = "; café\r\n[Colors]\r\n; palette note\r\nRed = 48,0,0\r\n\r\n[Extra]\r\nx=keep\r\n"
    colors = "; café\r\n[game]\r\nP1_BUTTON1=Red\r\n\r\n; do not touch\r\n"
    xml = '<root><!-- café --><control color="Red"/></root>\r\n'
    for name, text in ((ledblinky.COLOR_RGB_NAME, palette), (ledblinky.COLORS_INI_NAME, colors),
                       (ledblinky.CONTROLS_XML_NAME, xml)):
        (tmp_path / name).write_bytes(_encode_legacy_text(text, encoding))
    ledblinky.apply_color_rename(Config(ledblinky_dir=str(tmp_path)), "Red", "Ruby",
                          dry_run=False, backup=False)
    assert (tmp_path / ledblinky.COLOR_RGB_NAME).read_bytes() == _encode_legacy_text(palette.replace("Red =", "Ruby ="), encoding)
    assert (tmp_path / ledblinky.COLORS_INI_NAME).read_bytes() == _encode_legacy_text(colors.replace("=Red", "=Ruby"), encoding)
    assert (tmp_path / ledblinky.CONTROLS_XML_NAME).read_bytes() == _encode_legacy_text(xml.replace('"Red"', '"Ruby"'), encoding)


@pytest.mark.parametrize("name, why", [
    ('Pi"nk', "allowed"), ("a&b", "allowed"), ("<b>", "allowed"), ("a=b", "allowed"), ("x;y", "allowed"),
    ("[x]", "allowed"), ("  ", "empty"), ("blue", "already exists"), ("Blue ", "already exists"),
])
def test_color_rename_refuses_what_adding_a_color_refuses(tmp_path, name, why):
    """The name went into LEDBlinkyControls.xml and Color-RGB.ini as typed."""
    (tmp_path / ledblinky.COLOR_RGB_NAME).write_text("[Colors]\nRed=48,0,0\nBlue=0,0,48\n", encoding="utf-8")
    (tmp_path / ledblinky.CONTROLS_XML_NAME).write_text('<root><control color="Red"/></root>', encoding="utf-8")
    cfg = Config(ledblinky_dir=str(tmp_path))
    for change in (lambda: ledblinky.apply_color_rename(cfg, "Red", name, dry_run=False, backup=False),
                   lambda: ledblinky.add_color(cfg, name, 1, 2, 3, dry_run=False, backup=False)):
        with pytest.raises(ValueError, match=why):
            change()
    assert "Red=48,0,0\nBlue=0,0,48\n" in (tmp_path / ledblinky.COLOR_RGB_NAME).read_text(encoding="utf-8")
    assert 'color="Red"' in (tmp_path / ledblinky.CONTROLS_XML_NAME).read_text(encoding="utf-8")


def test_color_rename_may_change_only_the_case(tmp_path):
    (tmp_path / ledblinky.COLOR_RGB_NAME).write_text("[Colors]\nred=48,0,0\n", encoding="utf-8")
    result = ledblinky.apply_color_rename(Config(ledblinky_dir=str(tmp_path)), "red", " Red ",
                                          dry_run=False, backup=False)
    assert result.new_name == "Red"
    assert "Red=48,0,0" in (tmp_path / ledblinky.COLOR_RGB_NAME).read_text(encoding="utf-8")


def test_recolor_without_rename_leaves_colors_ini_and_controls_xml_alone(tmp_path):
    (tmp_path / ledblinky.COLOR_RGB_NAME).write_text("[Colors]\nRed = 48,0,0\n", encoding="utf-8")
    colors = tmp_path / ledblinky.COLORS_INI_NAME
    xml = tmp_path / ledblinky.CONTROLS_XML_NAME
    colors.write_bytes(b"[game]\nP1_BUTTON1=Red\n")
    xml.write_bytes(b'<root><control color="Red"/></root>\n')
    result = ledblinky.apply_color_rename(Config(ledblinky_dir=str(tmp_path)), "Red", "Red",
                                          new_r=40, new_g=0, new_b=0, dry_run=False, backup=True)
    assert (result.colors_ini_replacements, result.controls_xml_replacements) == (0, 0)
    assert colors.read_bytes() == b"[game]\nP1_BUTTON1=Red\n"
    assert xml.read_bytes() == b'<root><control color="Red"/></root>\n'
    assert all(ledblinky.COLOR_RGB_NAME in str(p) for p in result.backup_paths)
    assert "Red = 40,0,0" in (tmp_path / ledblinky.COLOR_RGB_NAME).read_text(encoding="utf-8")


def test_edit_preserves_undefined_ansi_bytes(tmp_path):
    path = tmp_path / "Settings.ini"
    before = b"; caf\xe9 \x81\r\n[GameOptions]\r\nGamePlayLWAFile=Random.lwa\r\n"
    path.write_bytes(before)
    ledblinky.patch_ledblinky_settings(Config(ledblinky_dir=str(tmp_path)), game_play_lwa_file="",
                                       dry_run=False, backup=False)
    assert path.read_bytes() == before.replace(b"=Random.lwa", b"=")


def test_hook_patch_preserves_crlf_and_missing_final_newline():
    text = "; café\r\n[Main]\r\nStart_Hyperspin_Process=LEDBlinky.exe\r\nuntouched=1"
    result, changed = ledblinky._comment_out_hooks(text)
    assert changed == 1
    assert result == text.replace("Start_Hyperspin_Process=LEDBlinky.exe",
                                 ";Start_Hyperspin_Process=LEDBlinky.exe  " + ledblinky.LEDBLINKY_DISABLE_TAG)
    assert ledblinky._comment_out_hooks(result) == (result, 0)
