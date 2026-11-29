"""Tests for `mame-inputs`: a MAME game's real controls and keys, read from MAME itself.

MAME is never started: a fake ``subprocess.Popen`` plays MAME and its Lua
plugin, writing the plugin's list into the working folder it was given (and
a cfg, as MAME saves one on exit).  Each test builds its own MAME folder,
cabinet and LEDBlinky input map in a temp dir.
"""
from __future__ import annotations

import csv
import json
import subprocess

import pytest
from click.testing import CliRunner

from spindoctor import cli as cli_module
from spindoctor import mame_inputs as mi
from spindoctor.config import Config


def _write(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _line(tag, name, typ, cls, player=1, analog=False, std="", inc="", dec="", flags=()):
    """One line of the plugin's list."""
    parts = [tag, name, str(typ), cls, str(player), "A" if analog else "D", f"std={std}"]
    if analog:
        parts += [f"inc={inc}", f"dec={dec}"]
    return "\t".join(parts + list(flags))


def _dump(game, lines, description="", end=True):
    text = f"# spindoctor-mame-inputs\t1\n# machine\t{game}\t{description}\n" + "".join(
        line + "\n" for line in lines)
    return text + ("# end\n" if end else "")


# MAME 0.214's list for a driving game, as the plugin writes it: the brake
# (Pedal 2) is on Left Alt, which no panel key sends; Turbo and the gas
# share A.
TOUTRUN = _dump("toutrun", [
    _line(":ADC.1", "P1 Pedal 1", 158, "controller", analog=True,
          std="JOYCODE_1_ZAXIS_NEG", inc="KEYCODE_A"),
    _line(":ADC.2", "P1 Pedal 2", 159, "controller", analog=True,
          std="JOYCODE_1_RZAXIS_NEG", inc="KEYCODE_LALT"),
    _line(":ADC.0", "Paddle", 156, "controller", analog=True,
          std="JOYCODE_1_XAXIS OR MOUSECODE_1_XAXIS", inc="KEYCODE_RIGHT", dec="KEYCODE_LEFT"),
    _line(":SERVICE", "Turbo", 67, "controller", std="KEYCODE_A"),
    _line(":SERVICE", "Gear Shift", 66, "controller", std="KEYCODE_C", flags=["toggle"]),
    _line(":SERVICE", "Coin 1", 17, "misc", std="KEYCODE_S"),
    _line(":SERVICE", "Service Mode", 40, "misc", std="KEYCODE_F2"),
    _line(":SERVICE", "1 Player Start", 7, "misc", std="KEYCODE_R"),
], description="Turbo Out Run (Out Run upgrade)")

PANEL = mi.parse_panel_keys("A B C V D E F W R S G H I Y J K L X T U N Q M O UP DOWN LEFT RIGHT")


def _controls(lines):
    return mi.parse_dump(_dump("game", lines)).controls


# ── the plugin's list ─────────────────────────────────────────────────────────

def test_parse_dump_reads_every_input():
    dump = mi.parse_dump(TOUTRUN)
    assert dump.game == "toutrun"
    assert dump.description == "Turbo Out Run (Out Run upgrade)"
    assert dump.complete and not dump.error
    assert len(dump.controls) == 8
    brake = next(c for c in dump.controls if c.name == "P1 Pedal 2")
    assert brake.analog and brake.player == 1 and brake.cls == "controller" and brake.type == "159"
    assert brake.seqs == {"standard": "JOYCODE_1_RZAXIS_NEG", "increment": "KEYCODE_LALT",
                          "decrement": ""}
    gear = next(c for c in dump.controls if c.name == "Gear Shift")
    assert not gear.analog and gear.seqs["standard"] == "KEYCODE_C"


def test_parse_dump_flags_kind_error_and_missing_end():
    text = _dump("x", [
        _line(":IN0", "P1 Button 1", 70, "controller", std="KEYCODE_A", flags=["off", "kind=P1_BUTTON1"]),
    ], end=False) + "# error\tsomething broke\n"
    dump = mi.parse_dump(text)
    assert not dump.complete
    assert dump.error == "something broke"
    (c,) = dump.controls
    assert not c.enabled and c.kind == "P1_BUTTON1"


@pytest.mark.parametrize("seq, alts", [
    ("KEYCODE_A", [["KEYCODE_A"]]),
    ("KEYCODE_A OR JOYCODE_1_BUTTON1", [["KEYCODE_A"], ["JOYCODE_1_BUTTON1"]]),
    ("KEYCODE_LSHIFT KEYCODE_A", [["KEYCODE_LSHIFT", "KEYCODE_A"]]),
    ("KEYCODE_A NOT KEYCODE_LSHIFT", [["KEYCODE_A"]]),
    ("NONE", []),
    ("", []),
    ("?", []),
])
def test_alternatives(seq, alts):
    assert mi.alternatives(seq) == alts


def test_plugin_files():
    assert json.loads(mi.PLUGIN_JSON)["plugin"]["name"] == mi.PLUGIN_NAME
    assert 'name = "spindoctor_inputs"' in mi.PLUGIN_LUA
    # register_periodic crashes MAME 0.214; the list is written once, at start.
    assert "register_start" in mi.PLUGIN_LUA and "register_periodic" not in mi.PLUGIN_LUA
    assert '"out/"' in mi.PLUGIN_LUA and "# end" in mi.PLUGIN_LUA
    assert "machine:exit()" in mi.PLUGIN_LUA


# ── the panel ─────────────────────────────────────────────────────────────────

def test_parse_panel_keys():
    panel = mi.parse_panel_keys("a, B;UP KEYCODE_LCONTROL|JOYCODE_1_BUTTON1", 3)
    assert panel.codes == {"KEYCODE_A", "KEYCODE_B", "KEYCODE_UP", "KEYCODE_LCONTROL",
                           "JOYCODE_1_BUTTON1"}
    assert panel.players == 3 and panel.source == "--panel-keys"
    assert mi.parse_panel_keys("A").players == 2
    with pytest.raises(ValueError):
        mi.parse_panel_keys("A-B")


def _default_cfg(ports):
    body = "".join(f'<port type="{kind}"><newseq type="standard">{seq}</newseq></port>'
                   for kind, seq in ports.items())
    return ('<?xml version="1.0"?>\n<mameconfig version="10">\n<system name="default">\n'
            f"<input>\n{body}\n</input>\n</system>\n</mameconfig>\n")


def _mame(folder, ini="", default=None, games=None, boot=True):
    """A MAME folder: mame64.exe, mame.ini, plugins\\boot.lua, cfg\\default.cfg and game cfgs."""
    _write(folder / "mame64.exe", "not really MAME")
    _write(folder / "mame.ini", ini or "rompath                   roms\ncfg_directory             cfg\n")
    if boot:
        _write(folder / "plugins" / "boot.lua", "-- MAME's own boot.lua\n")
    if default is not None:
        _write(folder / "cfg" / "default.cfg", _default_cfg(default))
    for game, text in (games or {}).items():
        _write(folder / "cfg" / f"{game}.cfg", text)
    return folder / "mame64.exe"


def test_stick_keys_follow_default_cfg_then_mame(tmp_path):
    exe = _mame(tmp_path / "MAME", default={
        "P2_JOYSTICK_UP": "KEYCODE_N", "P2_JOYSTICK_DOWN": "KEYCODE_Q",
        "P2_JOYSTICK_LEFT": "KEYCODE_M", "P2_JOYSTICK_RIGHT": "KEYCODE_O OR JOYCODE_2_XAXIS_RIGHT_SWITCH"})
    keys, where = mi.stick_keys(exe.parent, exe.name, 2)
    assert keys == {"KEYCODE_UP", "KEYCODE_DOWN", "KEYCODE_LEFT", "KEYCODE_RIGHT",
                    "KEYCODE_N", "KEYCODE_Q", "KEYCODE_M", "KEYCODE_O"}
    assert where == "cfg\\default.cfg"
    keys, where = mi.stick_keys(exe.parent, exe.name, 3)
    assert {"KEYCODE_I", "KEYCODE_K", "KEYCODE_J", "KEYCODE_L"} <= keys


def test_stick_keys_read_the_ctrlr_file(tmp_path):
    exe = _mame(tmp_path / "MAME", ini="ctrlr                     panel\nctrlrpath                 ctrlr\n")
    _write(tmp_path / "MAME" / "ctrlr" / "panel.cfg", _default_cfg({"P1_JOYSTICK_UP": "KEYCODE_8"}))
    keys, where = mi.stick_keys(exe.parent, exe.name, 1)
    assert keys == {"KEYCODE_8", "KEYCODE_DOWN", "KEYCODE_LEFT", "KEYCODE_RIGHT"}
    assert where == "ctrlr\\panel.cfg"
    keys, where = mi.stick_keys((tmp_path / "MAME"), exe.name, 0)
    assert keys == set()


INPUT_MAP = """<?xml version="1.0" encoding="UTF-8"?>
<dat>
  <ledController type="3" id="1" name="PACLED64">
    <port number="1" label="TRACKBALL" type="R" inputCodes="TRACKBALL"/>
    <port number="2" label="P1B1" type="R" inputCodes="KEYCODE_LCONTROL"/>
    <port number="3" label="P1B2" type="R" inputCodes="KEYCODE_LALT|KEYCODE_Z"/>
    <port number="4" label="P1START" type="R" inputCodes="KEYCODE_1"/>
    <port number="5" label="P2B1" type="R" inputCodes="KEYCODE_A"/>
    <port number="6" label="P2START" type="R" inputCodes="KEYCODE_2"/>
    <port number="7" label="EXIT" type="R" inputCodes="KEYCODE_ESC"/>
    <port number="8" label="" type="" inputCodes=""/>
  </ledController>
</dat>
"""


def test_panel_from_input_map(tmp_path):
    exe = _mame(tmp_path / "MAME")
    assert mi.panel_from_input_map(str(tmp_path / "LEDBlinky"), exe.parent, exe.name) is None
    assert mi.panel_from_input_map("", exe.parent, exe.name) is None
    _write(tmp_path / "LEDBlinky" / "LEDBlinkyInputMap.xml", INPUT_MAP)
    panel = mi.panel_from_input_map(str(tmp_path / "LEDBlinky"), exe.parent, exe.name)
    assert panel.players == 2
    assert {"KEYCODE_LCONTROL", "KEYCODE_LALT", "KEYCODE_Z", "KEYCODE_1", "KEYCODE_A",
            "KEYCODE_2", "KEYCODE_ESC"} <= panel.codes
    assert {"KEYCODE_UP", "KEYCODE_R", "KEYCODE_F", "KEYCODE_D", "KEYCODE_G"} <= panel.codes
    assert "TRACKBALL" not in panel.codes and "KEYCODE_I" not in panel.codes
    assert panel.source == "LEDBlinkyInputMap.xml (buttons) and MAME's defaults (sticks), players 1-2"
    three = mi.panel_from_input_map(str(tmp_path / "LEDBlinky"), exe.parent, exe.name, players=3)
    assert three.players == 3 and "KEYCODE_I" in three.codes


# ── the checks ────────────────────────────────────────────────────────────────

def test_toutrun_brake_off_the_panel_and_gas_shared_with_turbo():
    dump = mi.parse_dump(TOUTRUN)
    found = mi.check_controls("toutrun", dump.controls, PANEL)
    assert [(o.control.name, o.seq_type, o.keys) for o in found.off_panel] == [
        ("P1 Pedal 2", "increment", ["KEYCODE_LALT"])]
    assert [(s.keys, [c.name for c in s.controls]) for s in found.shared] == [
        (["KEYCODE_A"], ["P1 Pedal 1", "Turbo"])]
    assert found.problems
    # Service Mode (F2) is the operator's: not on the panel, and fine.
    assert not found.device_only and not found.unbound


def test_a_key_on_the_panel_or_a_combination_of_panel_keys_is_fine():
    found = mi.check_controls("g", _controls([
        _line(":IN0", "P1 Button 1", 70, "controller", std="KEYCODE_LCONTROL OR KEYCODE_A"),
        _line(":IN0", "P1 Button 2", 71, "controller", std="KEYCODE_B KEYCODE_C"),
        _line(":IN0", "P1 Button 3", 72, "controller", std="KEYCODE_C KEYCODE_LSHIFT"),
    ]), PANEL)
    assert [(o.control.name, o.keys) for o in found.off_panel] == [("P1 Button 3", ["KEYCODE_LSHIFT"])]


def test_a_driver_key_on_a_misc_input_counts_but_the_operators_dont():
    found = mi.check_controls("g", _controls([
        _line(":IN1", "Gear Shift", 3, "misc", std="KEYCODE_SPACE", flags=["toggle"]),
        _line(":IN1", "Coin 1", 17, "misc", std="KEYCODE_5"),
        _line(":IN1", "Service 1", 30, "misc", std="KEYCODE_9"),
        _line(":IN1", "Tilt", 41, "misc", std="KEYCODE_LSHIFT"),
        _line(":IN1", "Memory Reset", 44, "misc", std="KEYCODE_F1"),
        _line(":IN1", "Test", 3, "misc", std="KEYCODE_F2"),
    ]), PANEL)
    assert [o.control.name for o in found.off_panel] == ["Gear Shift", "Coin 1"]


def test_device_only_no_key_other_players_and_switched_off_inputs():
    found = mi.check_controls("g", _controls([
        _line(":IN0", "P1 Button 3", 72, "controller", std="JOYCODE_1_BUTTON3"),
        _line(":IN0", "P1 Button 4", 73, "controller", std="NONE"),
        _line(":AN0", "P1 Dial", 160, "controller", analog=True, std="MOUSECODE_1_XAXIS"),
        _line(":IN0", "P3 Button 1", 70, "controller", player=3, std="KEYCODE_RCONTROL"),
        _line(":IN0", "P1 Button 5", 74, "controller", std="KEYCODE_Z", flags=["off"]),
        _line(":KEY", "A", 300, "keyboard", std="KEYCODE_Z"),
    ]), PANEL)
    assert not found.off_panel and not found.problems
    assert [c.name for c in found.device_only] == ["P1 Button 3"]
    assert [c.name for c in found.unbound] == ["P1 Button 4", "P1 Dial"]
    assert found.other_players == 1


@pytest.mark.parametrize("name, player", [
    ("Coin 1", 1), ("Coin 3", 3), ("3 Players Start", 3), ("1 Player Start", 1), ("Start 2", 2),
    ("P2 Start", 2), ("Gear Shift", 1), ("Bill 1", 1),
])
def test_panel_player_of_a_misc_input(name, player):
    (c,) = _controls([_line(":IN1", name, 3, "misc", std="KEYCODE_5")])
    assert mi.panel_player(c) == player


def test_coins_and_starts_of_players_beyond_the_panel_dont_count():
    # A 2-player panel has no Coin 3 or 3 Players Start; a bill acceptor is the operator's.
    found = mi.check_controls("sfrush", _controls([
        _line(":IN1", "Coin 3", 19, "misc", std="KEYCODE_ASTERISK"),
        _line(":IN1", "3 Players Start", 9, "misc", std="KEYCODE_ENTER_PAD"),
        _line(":IN1", "Bill 1", 25, "misc", std="KEYCODE_BACKSPACE"),
        _line(":IN1", "Coin 2", 18, "misc", std="KEYCODE_6"),
    ]), PANEL)
    assert [o.control.name for o in found.off_panel] == ["Coin 2"]
    assert found.other_players == 2


def test_a_control_on_two_ports_is_reported_once():
    found = mi.check_controls("hotrod", _controls([
        _line(":IN0", "Coin 1", 17, "misc", std="KEYCODE_5"),
        _line(":IN2", "Coin 1", 17, "misc", std="KEYCODE_5"),
    ]), PANEL)
    assert [(o.control.tag, o.keys) for o in found.off_panel] == [(":IN0", ["KEYCODE_5"])]


def test_one_type_on_two_ports_is_one_control():
    # MAME gives every input of one type and player the same key on purpose.
    found = mi.check_controls("hcrash", _controls([
        _line(":IN0", "P1 Button 2", 71, "controller", std="KEYCODE_B"),
        _line(":IN2", "P1 Button 2", 71, "controller", std="KEYCODE_B"),
        _line(":IN1", "Coin 1", 17, "misc", std="KEYCODE_S"),
        _line(":IN3", "Coin 1", 17, "misc", std="KEYCODE_S"),
    ]), PANEL)
    assert not found.shared


def test_shared_keys_are_grouped_by_the_controls_they_press():
    found = mi.check_controls("g", _controls([
        _line(":IN0", "P1 Button 2", 71, "controller", std="KEYCODE_B OR KEYCODE_LALT"),
        _line(":AN1", "P1 Pedal 2", 159, "controller", analog=True, inc="KEYCODE_B OR KEYCODE_LALT"),
        _line(":IN1", "2 Players Start", 8, "misc", std="KEYCODE_T"),
        _line(":IN1", "Tilt", 41, "misc", std="KEYCODE_T"),
        _line(":IN0", "P1 Button 3", 72, "controller", std="KEYCODE_C KEYCODE_B"),  # a combination
        _line(":IN0", "P1 Button 4", 73, "controller", std="KEYCODE_V NOT KEYCODE_B"),
    ]), PANEL)
    assert [(s.keys, [c.name for c in s.controls]) for s in found.shared] == [
        (["KEYCODE_B"], ["P1 Button 2", "P1 Pedal 2"]),
        (["KEYCODE_T"], ["2 Players Start", "Tilt"]),
    ]
    # Without a panel every key counts, LALT too.
    found = mi.check_controls("g", found.controls, None)
    assert [s.keys for s in found.shared] == [["KEYCODE_B", "KEYCODE_LALT"], ["KEYCODE_T"]]


def test_a_shared_key_the_panel_cant_press_is_reported_as_off_the_panel_only():
    found = mi.check_controls("drivedge", _controls([
        _line(":IN0", "Horn", 3, "misc", std="KEYCODE_SPACE"),
        _line(":AN2", "P1 Pedal 3", 160, "controller", analog=True, inc="KEYCODE_SPACE"),
    ]), PANEL)
    assert [o.control.name for o in found.off_panel] == ["Horn", "P1 Pedal 3"]
    assert not found.shared


def test_joystick_codes_count_as_keys_only_when_the_panel_sends_them():
    lines = [_line(":IN0", "P1 Button 1", 70, "controller", std="JOYCODE_1_BUTTON1"),
             _line(":IN0", "P1 Button 2", 71, "controller", std="JOYCODE_1_BUTTON1")]
    assert not mi.check_controls("g", _controls(lines), PANEL).shared
    pad_panel = mi.parse_panel_keys("JOYCODE_1_BUTTON1 JOYCODE_1_BUTTON2")
    found = mi.check_controls("g", _controls(lines), pad_panel)
    assert [s.keys for s in found.shared] == [["JOYCODE_1_BUTTON1"]]
    assert not found.device_only and not found.off_panel


def test_without_a_panel_only_shared_keys_are_checked():
    found = mi.check_controls("toutrun", mi.parse_dump(TOUTRUN).controls, None)
    assert not found.off_panel and not found.device_only and not found.unbound
    assert [s.keys for s in found.shared] == [["KEYCODE_A"]]


def test_keys_text():
    brake, paddle = [c for c in mi.parse_dump(TOUTRUN).controls if c.name in ("P1 Pedal 2", "Paddle")]
    assert mi.keys_text(brake) == "inc LALT / dec none"
    assert mi.keys_text(paddle) == "inc RIGHT / dec LEFT"
    (button,) = _controls([_line(":IN0", "P1 Button 1", 70, "controller",
                                 std="KEYCODE_LCONTROL OR JOYCODE_1_BUTTON1")])
    assert mi.keys_text(button) == "LCONTROL or JOYCODE_1_BUTTON1"


# ── running MAME (a fake one) ─────────────────────────────────────────────────

class FakeMame:
    """Plays MAME + the plugin: writes the list for the game it's given into its working folder."""

    def __init__(self, dumps=None, code=0, hang=False):
        self.dumps = dumps or {}
        self.code = code
        self.hang = hang
        self.calls = []
        self.cfgs_seen = []
        self.killed = 0

    def __call__(self, args, cwd=None, **kwargs):
        from pathlib import Path

        self.calls.append((list(args), cwd, kwargs))
        work = Path(cwd)
        self.cfgs_seen.append({p.name: p.read_text(encoding="utf-8") for p in (work / "cfg").iterdir()})
        game = args[1]
        if game in self.dumps:
            (work / "out" / f"{game}.txt").write_text(self.dumps[game], encoding="utf-8")
        (work / "cfg" / f"{game}.cfg").write_text("<saved by MAME as it exits/>", encoding="utf-8")
        (work / "nvram" / game).mkdir(exist_ok=True)
        return _FakeProc(self)


class _FakeProc:
    def __init__(self, fake):
        self.fake = fake

    def wait(self, timeout=None):
        if self.fake.hang and not self.fake.killed:
            raise subprocess.TimeoutExpired("mame64.exe", timeout)
        return self.fake.code

    def kill(self):
        self.fake.killed += 1


@pytest.fixture(autouse=True)
def _no_running_mame(monkeypatch):
    monkeypatch.setattr(mi, "_running", lambda name: False)


def _snapshot(folder):
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def test_runner_reads_the_list_and_writes_nothing_into_mames_folder(tmp_path, monkeypatch):
    exe = _mame(tmp_path / "MAME", default={"P1_JOYSTICK_UP": "KEYCODE_UP"},
                games={"toutrun": "<mameconfig><system name=\"toutrun\"/></mameconfig>"})
    before = _snapshot(tmp_path / "MAME")
    fake = FakeMame({"toutrun": TOUTRUN})
    monkeypatch.setattr(mi.subprocess, "Popen", fake)
    with mi.MameRunner(exe, [str(tmp_path / "Games" / "MAME")], tmp_path / "work") as runner:
        work = runner.work
        assert work.parent == tmp_path / "work" and work.name.startswith("spindoctor-mame-inputs-")
        # SpinDoctor's own boot.lua, which starts only the lister, not MAME's.
        assert (work / "plugins" / "boot.lua").read_text(encoding="utf-8") == mi.BOOT_LUA
        assert (work / "plugins" / mi.PLUGIN_NAME / "init.lua").read_text(encoding="utf-8") == mi.PLUGIN_LUA
        assert json.loads((work / "plugins" / mi.PLUGIN_NAME / "plugin.json").read_text())
        result = runner.run("toutrun")
    assert result.state == "ok"
    assert len(result.dump.controls) == 8
    args, cwd, kwargs = fake.calls[0]
    assert cwd == str(work)
    assert args[:3] == [str(exe), "toutrun", "-noreadconfig"]
    assert args[args.index("-rompath") + 1] == ";".join([str(tmp_path / "Games" / "MAME"),
                                                          str(tmp_path / "MAME" / "roms")])
    for option, name in (("-cfg_directory", "cfg"), ("-nvram_directory", "nvram"),
                         ("-input_directory", "inp"), ("-state_directory", "sta"),
                         ("-snapshot_directory", "snap"), ("-diff_directory", "diff"),
                         ("-comment_directory", "comments"), ("-pluginspath", "plugins"),
                         ("-video", "none"), ("-sound", "none")):
        assert args[args.index(option) + 1] == name
    # MAME got copies of default.cfg and the game's cfg in its working folder.
    assert set(fake.cfgs_seen[0]) == {"default.cfg", "toutrun.cfg"}
    assert fake.cfgs_seen[0]["toutrun.cfg"] == '<mameconfig><system name="toutrun"/></mameconfig>'
    assert _snapshot(tmp_path / "MAME") == before
    assert not work.exists()          # deleted afterwards
    assert list((tmp_path / "work").iterdir()) == []


def test_runner_starts_each_game_with_fresh_cfgs(tmp_path, monkeypatch):
    exe = _mame(tmp_path / "MAME", games={"b": "<b/>"})
    fake = FakeMame({"a": _dump("a", []), "b": _dump("b", [])})
    monkeypatch.setattr(mi.subprocess, "Popen", fake)
    with mi.MameRunner(exe, work_parent=tmp_path / "work") as runner:
        assert runner.run("a").state == "ok"
        assert runner.run("b").state == "ok"
    # The cfg MAME "saved" for a is gone before b starts; b gets its own.
    assert fake.cfgs_seen == [{}, {"b.cfg": "<b/>"}]


def test_runner_resolves_relative_executable_before_changing_directory(tmp_path, monkeypatch):
    exe = _mame(tmp_path / "MAME", default={"P1_JOYSTICK_UP": "KEYCODE_A"})
    monkeypatch.chdir(tmp_path)
    fake = FakeMame({"a": _dump("a", [])})
    monkeypatch.setattr(mi.subprocess, "Popen", fake)
    with mi.MameRunner(exe.relative_to(tmp_path), work_parent=tmp_path / "work") as runner:
        assert runner.run("a").state == "ok"
    assert fake.calls[0][0][0] == str(exe)
    assert fake.calls[0][0][fake.calls[0][0].index("-rompath") + 1] == str(exe.parent / "roms")
    assert "default.cfg" in fake.cfgs_seen[0]


@pytest.mark.parametrize("lines", [[], [
    _line(":IN0", "P1 Button 1", 70, "controller", std="KEYCODE_A"),
]])
def test_runner_rejects_a_plugin_error_even_with_an_end_marker(tmp_path, monkeypatch, lines):
    exe = _mame(tmp_path / "MAME")
    text = _dump("a", lines, end=False) + "# error\tcannot enumerate fields\n# end\n"
    monkeypatch.setattr(mi.subprocess, "Popen", FakeMame({"a": text}))
    with mi.MameRunner(exe, work_parent=tmp_path / "work") as runner:
        result = runner.run("a")
    assert result.state == "plugin error"
    assert result.dump.error == "cannot enumerate fields"


def test_runner_passes_the_ctrlr_file(tmp_path, monkeypatch):
    exe = _mame(tmp_path / "MAME", ini="ctrlr                     panel\nctrlrpath                 ctrlr\n")
    fake = FakeMame({"a": _dump("a", [])})
    monkeypatch.setattr(mi.subprocess, "Popen", fake)
    with mi.MameRunner(exe, work_parent=tmp_path / "work") as runner:
        runner.run("a")
    args = fake.calls[0][0]
    assert args[args.index("-ctrlr") + 1] == "panel"
    assert args[args.index("-ctrlrpath") + 1] == str(tmp_path / "MAME" / "ctrlr")


def test_runner_keeps_the_folder_when_asked(tmp_path, monkeypatch):
    exe = _mame(tmp_path / "MAME")
    monkeypatch.setattr(mi.subprocess, "Popen", FakeMame({"a": _dump("a", [])}))
    with mi.MameRunner(exe, work_parent=tmp_path / "work", keep=True) as runner:
        runner.run("a")
    assert (runner.work / "out" / "a.txt").is_file()


def test_runner_never_works_inside_mames_folder(tmp_path):
    exe = _mame(tmp_path / "MAME")
    with pytest.raises(ValueError):
        with mi.MameRunner(exe, work_parent=tmp_path / "MAME" / "temp"):
            pass
    assert not (tmp_path / "MAME" / "temp").exists()


def test_runner_needs_nothing_from_mames_plugins_folder(tmp_path, monkeypatch):
    # Copies of MAME often lack the plugins folder; the run brings its own boot.lua.
    exe = _mame(tmp_path / "MAME", boot=False)
    monkeypatch.setattr(mi.subprocess, "Popen", FakeMame({"a": _dump("a", [])}))
    with mi.MameRunner(exe, work_parent=tmp_path / "work") as runner:
        assert runner.run("a").state == "ok"
    assert not (tmp_path / "MAME" / "plugins").exists()


@pytest.mark.parametrize("fake, state", [
    (FakeMame(code=2), "exit 2 (missing ROM files)"),
    (FakeMame(code=0), "no output (MAME didn't run the plugin; old builds can't)"),
    (FakeMame({"a": _dump("a", [], end=False)}), "incomplete list"),
    (FakeMame({"a": _dump("a", [_line(":IN0", "P1 Button 1", 70, "controller", std="?")])}),
     "no keys in the list (this MAME's Lua can't read them)"),
])
def test_runner_says_why_a_game_has_no_list(tmp_path, monkeypatch, fake, state):
    exe = _mame(tmp_path / "MAME")
    monkeypatch.setattr(mi.subprocess, "Popen", fake)
    with mi.MameRunner(exe, work_parent=tmp_path / "work") as runner:
        assert runner.run("a").state == state


def test_runner_stops_a_game_that_hangs(tmp_path, monkeypatch):
    exe = _mame(tmp_path / "MAME")
    fake = FakeMame(hang=True)
    monkeypatch.setattr(mi.subprocess, "Popen", fake)
    with mi.MameRunner(exe, work_parent=tmp_path / "work", timeout=5) as runner:
        assert runner.run("a").state == "timeout"
    assert fake.killed == 1


def test_runner_refuses_odd_names_and_a_running_mame(tmp_path, monkeypatch):
    exe = _mame(tmp_path / "MAME")
    fake = FakeMame()
    monkeypatch.setattr(mi.subprocess, "Popen", fake)
    with mi.MameRunner(exe, work_parent=tmp_path / "work") as runner:
        assert runner.run("-listxml").state == "not a MAME set name"
        assert runner.run("..\\x").state == "not a MAME set name"
        monkeypatch.setattr(mi, "_running", lambda name: name == "mame64.exe")
        with pytest.raises(mi.MameBusy):
            runner.run("toutrun")
    assert fake.calls == []


# ── the command ───────────────────────────────────────────────────────────────

MAME_EMU = "MAME"


def _cabinet(tmp_path, wheels, input_map=True):
    """HyperSpin, RocketLauncher, LEDBlinky and a MAME folder.  *wheels*: wheel -> game names."""
    hs, rl, led = tmp_path / "HyperSpin", tmp_path / "RocketLauncher", tmp_path / "LEDBlinky"
    menu = "".join(f'<game name="{w}"/>' for w in wheels)
    _write(hs / "Databases" / "Main Menu" / "Main Menu.xml", f"<menu>{menu}</menu>")
    for wheel, games in wheels.items():
        xml = "".join(f'<game name="{g}"/>' for g in games)
        _write(hs / "Databases" / wheel / f"{wheel}.xml", f"<menu>{xml}</menu>")
        _write(rl / "Settings" / wheel / "Emulators.ini",
               f"[ROMS]\nDefault_Emulator={MAME_EMU}\nRom_Path=..\\Games\\{wheel}\n")
    _write(rl / "Settings" / "Global Emulators.ini",
           f"[{MAME_EMU}]\nEmu_Path=..\\Emulators\\MAME\\mame64.exe\nRom_Extension=zip\n")
    if input_map:
        _write(led / "LEDBlinkyInputMap.xml", INPUT_MAP.replace("KEYCODE_LALT|", ""))
    exe = _mame(tmp_path / "Emulators" / "MAME")
    (tmp_path / "Games").mkdir(exist_ok=True)
    config = Config(roms_dir=str(tmp_path / "Games"), hyperspin_dir=str(hs), rocketlauncher_dir=str(rl),
                    emulators_dir=str(tmp_path / "Emulators"), ledblinky_dir=str(led))
    return config, exe


def _invoke(monkeypatch, config, args, fake):
    monkeypatch.setattr(cli_module, "_cfg", lambda: config)
    monkeypatch.setattr(mi.subprocess, "Popen", fake)
    return CliRunner().invoke(cli_module.cli, ["mame-inputs", *args])


def test_cli_wheel_run_uses_the_input_map_and_the_wheels_rom_path(tmp_path, monkeypatch):
    config, exe = _cabinet(tmp_path, {"Driving Games": ["toutrun", "hcrash"], "Puzzle": ["tetris"]})
    hcrash = _dump("hcrash", [_line(":IN0", "P1 Button 1", 70, "controller", std="KEYCODE_LCONTROL")])
    fake = FakeMame({"toutrun": TOUTRUN, "hcrash": hcrash})
    report = tmp_path / "report.csv"
    result = _invoke(monkeypatch, config, ["--wheel", "Driving Games", "--work-dir", str(tmp_path / "w"),
                                           "--report", str(report)], fake)
    assert result.exit_code == 0, result.output
    assert [c[0][1] for c in fake.calls] == ["hcrash", "toutrun"]   # only that wheel's games
    args = fake.calls[0][0]
    rompath = args[args.index("-rompath") + 1].split(";")
    assert rompath[0] == str(tmp_path / "Games" / "Driving Games")
    out = " ".join(result.output.split())
    assert "Panel keys: LEDBlinkyInputMap.xml" in out
    # LALT isn't in this panel's map, so Turbo Out Run's brake is off the panel; LCONTROL is P1B1.
    assert "off the panel: P1 Pedal 2 (increment) on LALT" in out
    assert "one key, two controls: A: P1 Pedal 1 and Turbo" in out
    assert "hcrash (Driving Games): 1 control(s), each on a key the panel sends, no key on two" in out
    assert "2 game(s) read: 1 with a control on a key the panel doesn't send, 1 with one key on two controls" in out
    rows = list(csv.DictReader(report.open(encoding="utf-8")))
    brake = next(r for r in rows if r["control"] == "P1 Pedal 2")
    assert brake["game"] == "toutrun" and brake["wheels"] == "Driving Games"
    assert brake["increment"] == "KEYCODE_LALT" and brake["problem"] == "off the panel: LALT"
    turbo = next(r for r in rows if r["control"] == "Turbo")
    assert turbo["problem"] == "A also presses P1 Pedal 1"


def test_cli_named_games_with_a_given_mame_and_panel_keys(tmp_path, monkeypatch):
    config, exe = _cabinet(tmp_path, {"MAME": ["toutrun"]}, input_map=False)
    other = _mame(tmp_path / "Other MAME")
    fake = FakeMame({"toutrun": TOUTRUN})
    result = _invoke(monkeypatch, config, ["toutrun", "--mame", str(other), "--panel-keys", "A,B,C,LALT,S,R",
                                           "--work-dir", str(tmp_path / "w"), "--controls"], fake)
    assert result.exit_code == 0, result.output
    assert fake.calls[0][0][0] == str(other)
    out = " ".join(result.output.split())
    assert "Panel keys: --panel-keys" in out
    assert "off the panel: Paddle (increment) on RIGHT" in out
    assert "P1 Pedal 2: inc LALT / dec none" in out          # --controls


def test_cli_without_a_panel_checks_shared_keys_only(tmp_path, monkeypatch):
    config, exe = _cabinet(tmp_path, {"MAME": ["toutrun"]}, input_map=False)
    result = _invoke(monkeypatch, config, ["toutrun", "--work-dir", str(tmp_path / "w")],
                     FakeMame({"toutrun": TOUTRUN}))
    assert result.exit_code == 0, result.output
    out = " ".join(result.output.split())
    assert "only keys two controls share are checked" in out
    assert "off the panel" not in out
    assert "one key, two controls: A: P1 Pedal 1 and Turbo" in out
    assert "(panel keys unknown): 1 with one key on two controls" in out


def test_cli_reports_games_mame_couldnt_start(tmp_path, monkeypatch):
    config, exe = _cabinet(tmp_path, {"MAME": ["cartfury"]})
    result = _invoke(monkeypatch, config, ["cartfury", "--work-dir", str(tmp_path / "w")], FakeMame(code=2))
    assert result.exit_code == 0, result.output
    out = " ".join(result.output.split())
    assert "cartfury (MAME): no list (exit 2 (missing ROM files))" in out
    assert "0 game(s) read" in out and "1 not read" in out


def test_cli_reports_plugin_errors_instead_of_a_clean_game(tmp_path, monkeypatch):
    config, exe = _cabinet(tmp_path, {"MAME": ["toutrun"]})
    text = _dump("toutrun", [], end=False) + "# error\tcannot enumerate fields\n# end\n"
    report = tmp_path / "report.csv"
    result = _invoke(monkeypatch, config, ["toutrun", "--work-dir", str(tmp_path / "w"),
                                         "--report", str(report)], FakeMame({"toutrun": text}))
    assert result.exit_code == 0, result.output
    out = " ".join(result.output.split())
    assert "no list (plugin error: cannot enumerate fields)" in out
    assert "0 game(s) read" in out and "1 not read" in out
    with report.open(encoding="utf-8") as stream:
        assert list(csv.DictReader(stream))[0]["problem"] == "plugin error: cannot enumerate fields"


def test_cli_needs_games_or_a_wheel_and_real_set_names(tmp_path, monkeypatch):
    config, exe = _cabinet(tmp_path, {"MAME": ["toutrun"]})
    fake = FakeMame()
    assert _invoke(monkeypatch, config, [], fake).exit_code == 2
    result = _invoke(monkeypatch, config, ["toutrun.zip"], fake)
    assert result.exit_code == 2 and "not a MAME set name: toutrun.zip" in result.output
    result = _invoke(monkeypatch, config, ["toutrun", "--panel-keys", "A-B"], fake)
    assert result.exit_code == 2
    assert fake.calls == []


def test_cli_names_games_no_wheel_starts_with_mame(tmp_path, monkeypatch):
    config, exe = _cabinet(tmp_path, {"MAME": ["toutrun"]})
    fake = FakeMame()
    result = _invoke(monkeypatch, config, ["nosuchgame"], fake)
    assert result.exit_code == 0, result.output
    out = " ".join(result.output.split())
    assert "Not on a visible wheel that starts it with MAME: nosuchgame" in out
    assert "Nothing to run." in out
    assert fake.calls == []


def test_cli_stops_when_that_mame_is_already_running(tmp_path, monkeypatch):
    config, exe = _cabinet(tmp_path, {"MAME": ["toutrun"]})
    monkeypatch.setattr(mi, "_running", lambda name: True)
    fake = FakeMame({"toutrun": TOUTRUN})
    result = _invoke(monkeypatch, config, ["toutrun", "--work-dir", str(tmp_path / "w")], fake)
    assert result.exit_code == 1
    assert "already running" in result.output
    assert fake.calls == []
    assert list((tmp_path / "w").iterdir()) == []
