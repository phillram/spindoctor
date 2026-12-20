"""LEDBlinky profiles light a MAME driving game's pedals.

A key presses a MAME pedal (``P1_PEDAL``, usually the gas; ``P1_PEDAL2``, the
brake; ``P1_PEDAL3``) through the port's ``increment`` sequence, and
LEDBlinky's ``Controls.ini`` lists a game's buttons but never its pedals.
``ledblinky profiles`` read only buttons, Start and Coin from MAME's cfgs, so
a driving wheel run on MAME lit no gas and no brake.
"""
from __future__ import annotations

import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from spindoctor import ledblinky_library as ll, ledblinky_profiles as lp
from spindoctor.config import Config

INPUT_MAP = Path(__file__).resolve().parent.parent / "docs" / "reference" / "LEDBlinkyInputMap.xml"

CONTROLS_XML = """<?xml version="1.0"?>
<dat>
  <emulator emuname="OTHER" emuDesc="">
    <controlGroup groupName="DEFAULT" numPlayers="2" />
  </emulator>
</dat>
"""


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _port(kind: str, tag: str = "", **seqs: str) -> str:
    """One ``<port>``; *seqs* are its ``standard`` / ``increment`` sequences, as MAME writes them."""
    attrs = f' tag="{tag}" mask="255" defvalue="0"' if tag else ""
    body = "".join(f'\n<newseq type="{t}">\n    {s}\n</newseq>' for t, s in seqs.items())
    return f'<port type="{kind}"{attrs}>{body}\n</port>'


def _cfg(system: str, *ports: str) -> str:
    return ('<?xml version="1.0"?>\n<mameconfig version="10">\n'
            f'<system name="{system}">\n<input>\n{"".join(ports)}\n</input>\n</system>\n</mameconfig>\n')


#: The folder's default.cfg: buttons 1-2 on C and D, gas and brake on the top
#: row's first two buttons (A, B; player 2 G, H), the axes off (NONE).
DEFAULT_CFG = _cfg(
    "default",
    _port("P1_BUTTON1", standard="KEYCODE_C"), _port("P1_BUTTON2", standard="KEYCODE_D"),
    _port("START1", standard="KEYCODE_R"), _port("COIN1", standard="KEYCODE_S"),
    _port("START2", standard="KEYCODE_T"), _port("COIN2", standard="KEYCODE_U"),
    _port("P1_PEDAL", standard="NONE", increment="KEYCODE_A"),
    _port("P1_PEDAL2", standard="NONE", increment="KEYCODE_B"),
    _port("P2_PEDAL", standard="NONE", increment="KEYCODE_G"),
    _port("P2_PEDAL2", standard="NONE", increment="KEYCODE_H"))

GAME_CFGS = {
    # Gas set in the game (an axis and a key of its own), brake named with no
    # key of its own (only its sensitivity changed): the folder's B.
    "racer": _cfg("racer",
                  _port("P1_PEDAL", ":GAS", standard="JOYCODE_1_YAXIS", increment="KEYCODE_F"),
                  '<port tag=":BRAKE" type="P1_PEDAL2" mask="255" defvalue="0" sensitivity="50" />'),
    # Set up for a steering wheel: the brake's increment is NONE, so no key brakes.
    "wheelonly": _cfg("wheelonly",
                      _port("P1_PEDAL", ":GAS", increment="KEYCODE_A"),
                      _port("P1_PEDAL2", ":BRAKE", standard="JOYCODE_1_RZAXIS", increment="NONE")),
    # Two players, both on the folder's pedal keys.
    "duo": _cfg("duo", _port("P1_PEDAL", ":GAS1"), _port("P2_PEDAL", ":GAS2")),
    # No pedals: one button remapped, as before.
    "shooter": _cfg("shooter", _port("P1_BUTTON1", ":IN0", standard="KEYCODE_V")),
}


@pytest.fixture
def mame(tmp_path):
    """A driving wheel's MAME folder."""
    folder = tmp_path / "MAME (Driving Games)"
    _write(folder / "mame.ini", "ctrlr                     \n")
    _write(folder / "cfg" / "default.cfg", DEFAULT_CFG)
    for game, text in GAME_CFGS.items():
        _write(folder / "cfg" / f"{game}.cfg", text)
    return folder


def _db(root: Path, system: str, games: list[str], suffix: str = "") -> None:
    body = "".join(f'  <game name="{n}">\n    <description>{n}{suffix}</description>\n  </game>\n' for n in games)
    _write(root / "Databases" / system / f"{system}.xml", f"<menu>\n{body}</menu>\n")


@pytest.fixture
def cabinet(tmp_path, monkeypatch, mame):
    """A Driving Games wheel on that MAME, with LEDBlinky's files."""
    monkeypatch.setattr(ll, "LIBRARY_DIR", tmp_path / "ledblinky_library")
    root = tmp_path / "Arcade"
    led = root / "LEDBlinky"
    led.mkdir(parents=True)
    shutil.copy(INPUT_MAP, led / lp.INPUT_MAP_NAME)
    _write(led / "LEDBlinkyControls.xml", CONTROLS_XML)
    _write(led / "Controls.ini",
           "[racer]\nnumPlayers=1\nalternating=0\nP1_BUTTON1=1\nP1_START=1\nP1_COIN=1\n\n"
           "[wheelonly]\nnumPlayers=1\nalternating=0\nP1_START=1\nP1_COIN=1\n\n"
           "[duo]\nnumPlayers=2\nalternating=0\nP1_START=1\nP1_COIN=1\nP2_START=1\nP2_COIN=1\n\n"
           "[shooter]\nnumPlayers=1\nalternating=0\nP1_BUTTON1=1\nP1_BUTTON2=1\nP1_START=1\nP1_COIN=1\n")
    _write(led / "Colors.ini", "")
    settings = root / "RocketLauncher" / "Settings"
    _write(settings / "Global Emulators.ini",
           "[MAME (Driving Games)]\nEmu_Path=..\\Emulators\\MAME (Driving Games)\\mame64.exe\n")
    _write(settings / "Driving Games" / "Emulators.ini", "[ROMS]\nDefault_Emulator=MAME (Driving Games)\n")
    _db(root, "Main Menu", ["Driving Games", "Favorites"])
    _db(root, "Driving Games", list(GAME_CFGS))
    _db(root, "Favorites", ["racer"], suffix=" (Driving Games)")
    return Config(hyperspin_dir=str(root), rocketlauncher_dir=str(root / "RocketLauncher"),
                  emulators_dir=str(mame.parent), ledblinky_dir=str(led))


def _lit(group, panel):
    return sorted({panel[k] for c in group.iter("control")
                   for k in (c.get("inputCodes") or "").split("|") if k in panel})


# ── reading MAME's cfgs ───────────────────────────────────────────────────────

def test_cfg_ports_take_a_pedals_increment_not_its_axis(tmp_path):
    cfg = _write(tmp_path / "game.cfg", _cfg(
        "game",
        _port("P1_PEDAL", ":GAS", standard="JOYCODE_1_YAXIS", increment="KEYCODE_F OR JOYCODE_1_BUTTON1"),
        '<port tag=":BRAKE" type="P1_PEDAL2" mask="255" defvalue="0" sensitivity="50" />',
        _port("P1_PEDAL3", ":CLUTCH", increment="NONE"),
        _port("P1_BUTTON1", ":IN0", standard="KEYCODE_C")))
    assert lp._mame_cfg_ports(cfg) == {
        "P1_PEDAL": ["KEYCODE_F"],
        "P1_PEDAL2": None,          # the game has it, on the folder-wide key
        "P1_PEDAL3": [],            # no key presses it
        "P1_BUTTON1": ["KEYCODE_C"],
    }
    # A folder-wide pedal that sets only the axis says nothing about its key.
    default = _write(tmp_path / "default.cfg", _cfg("default", _port("P1_PEDAL", standard="JOYCODE_1_YAXIS")))
    assert lp._mame_cfg_ports(default) == {}


def test_a_games_pedals_take_its_own_key_else_the_folders(mame):
    idx = lp.MameIndex(mame, "mame64.exe")
    racer = idx.keymap("racer")
    assert racer.get(1, "PEDAL") == ["KEYCODE_F"]       # its own increment
    assert racer.get(1, "PEDAL2") == ["KEYCODE_B"]      # named with none: default.cfg's
    assert racer.get(1, "BUTTON1") == ["KEYCODE_C"]     # buttons as before
    assert idx.keymap("wheelonly").get(1, "PEDAL2") == []
    duo = idx.keymap("duo")
    assert (duo.get(1, "PEDAL"), duo.get(2, "PEDAL")) == (["KEYCODE_A"], ["KEYCODE_G"])


def test_folder_pedal_keys_reach_no_game_that_doesnt_name_them(mame):
    idx = lp.MameIndex(mame, "mame64.exe")
    buttons = {(1, "BUTTON1"): ["KEYCODE_C"], (1, "BUTTON2"): ["KEYCODE_D"],
               (1, "START"): ["KEYCODE_R"], (1, "COIN"): ["KEYCODE_S"],
               (2, "START"): ["KEYCODE_T"], (2, "COIN"): ["KEYCODE_U"]}
    assert idx.keymap().keys == buttons
    assert idx.keymap("nocfg").keys == buttons
    assert idx.keymap("shooter").keys == {**buttons, (1, "BUTTON1"): ["KEYCODE_V"]}
    # A console driver's keymap reads buttons only, as before.
    _write(mame / "cfg" / "pedalonly.cfg", _cfg("pedalonly", _port("P1_PEDAL", ":P", increment="KEYCODE_A")))
    assert idx.driver_keymap("pedalonly") is None


# ── building the profile ──────────────────────────────────────────────────────

def test_arcade_group_lights_the_pedals_controls_ini_leaves_out():
    panel = lp.load_panel(INPUT_MAP.parent)
    km = lp.Keymap(source="t", keys={(1, "BUTTON1"): ["KEYCODE_C"], (1, "START"): ["KEYCODE_R"],
                                     (1, "COIN"): ["KEYCODE_S"], (1, "PEDAL"): ["KEYCODE_A"],
                                     (1, "PEDAL2"): ["KEYCODE_B"], (1, "PEDAL3"): []})
    ctl = {"numPlayers": "1", "P1_BUTTON1": "1", "P1_START": "1", "P1_COIN": "1"}
    g = lp.build_arcade_group("racer", ctl, {}, km, panel, "", {1: "Gear Shift"})
    assert [(c.name, c.voice, c.input_codes) for c in g.controls] == [
        ("P1_BUTTON1", "Gear Shift", ["KEYCODE_C"]),
        ("START1", "Start Game", ["KEYCODE_R"]),
        ("COIN1", "Insert Coin", ["KEYCODE_S"]),
        ("P1_PEDAL", "Pedal 1", ["KEYCODE_A"]),
        ("P1_PEDAL2", "Pedal 2", ["KEYCODE_B"]),    # pedal 3 has no key: dark
    ]


def test_a_pedal_on_a_listed_buttons_key_is_not_added_twice():
    panel = lp.load_panel(INPUT_MAP.parent)
    km = lp.Keymap(source="t", keys={(1, "BUTTON1"): ["KEYCODE_A"], (1, "PEDAL"): ["KEYCODE_A"],
                                     (1, "PEDAL2"): ["KEYCODE_B"]})
    g = lp.build_arcade_group("game", {"P1_BUTTON1": "1"}, {}, km, panel, "")
    assert [c.name for c in g.controls] == ["P1_BUTTON1", "P1_PEDAL2"]


def test_arcade_group_without_pedals_is_unchanged():
    panel = lp.load_panel(INPUT_MAP.parent)
    ctl = {"numPlayers": "2", "P1_BUTTON1": "1", "P1_BUTTON4": "1", "P1_START": "1", "P2_COIN": "1"}
    g = lp.build_arcade_group("sf2", ctl, {"P1_BUTTON1": "Red"}, lp.arcade_layout_keymap(), panel, "", {1: "Jab"})
    assert [(c.player, c.name, c.voice, c.color, c.input_codes) for c in g.controls] == [
        (1, "P1_BUTTON1", "Jab", "Red", ["KEYCODE_A"]),
        (1, "P1_BUTTON4", "", "White", ["KEYCODE_D"]),
        (1, "START1", "Start Game", "White", ["KEYCODE_R"]),
        (2, "COIN2", "Insert Coin", "White", ["KEYCODE_U"]),
    ]


# ── end to end ────────────────────────────────────────────────────────────────

def _groups(builder, system):
    emu = builder.doc.emulators()[lp.emu_key(system)]
    return {k: ET.fromstring(v[0].strip()) for k, v in lp.ControlsXmlDoc.groups(emu).items()}


def test_driving_wheel_on_mame_lights_gas_and_brake(cabinet):
    b = lp.plan_profiles(cabinet)
    groups = _groups(b, "Driving Games")
    panel = b.panel
    # Gas on F (its own key), brake on B (the folder's), the gear button on C.
    assert _lit(groups["RACER"], panel) == ["EXIT", "P1B2", "P1B3", "P1B7", "P1COIN", "P1START", "PAUSE"]
    # The gas lights; the brake has no key, so it stays dark.
    assert _lit(groups["WHEELONLY"], panel) == ["EXIT", "P1B1", "P1COIN", "P1START", "PAUSE"]
    assert _lit(groups["DUO"], panel) == ["EXIT", "P1B1", "P1COIN", "P1START", "P2B1",
                                          "P2COIN", "P2START", "PAUSE"]
    # A game with no pedals lights what it did before.
    assert _lit(groups["SHOOTER"], panel) == ["EXIT", "P1B4", "P1B5", "P1COIN", "P1START", "PAUSE"]
    # Favorites copies the game's profile, pedals and all.
    assert _lit(_groups(b, "Favorites")["RACER"], panel) == _lit(groups["RACER"], panel)
