"""A wheel's own MAME cfg folder and ctrlr file, from RocketLauncher's MAME module.

RocketLauncher's MAME module adds a wheel's ``StaticParameters`` and
``Parameters`` (its ``[<wheel>]`` section in ``Modules\\MAME\\<wheel>.ini`` or
``Modules\\MAME\\MAME.ini``) to MAME's command line, so one wheel can run with
``-cfg_directory cfg\\casino -ctrlr panel`` while the others use ``mame.ini``'s
``cfg`` folder and ``ctrlr``.  MAME takes its command line over ``mame.ini``.
The ``doctor`` Coin/Start, MAME key maps and MAME driving keys checks,
``mame-inputs`` and ``ledblinky profiles`` read what MAME reads for each
wheel.  Each test builds a small cabinet in a temp dir; MAME is never started.
"""
from __future__ import annotations

import pytest
from click.testing import CliRunner

from spindoctor import cli as cli_module
from spindoctor import coin_start, health
from spindoctor import ledblinky_profiles as lp
from spindoctor import mame_inputs as mi
from spindoctor.config import Config
from spindoctor.rl_rom_paths import _RomLookup

OK = health.Status.OK
WARN = health.Status.WARN
MAME = "MAME"
CASINO = "[Casino]\nStaticParameters=-ctrlr panel -cfg_directory cfg\\casino\n"
OWN = "-cfg_directory cfg\\casino -ctrlr panel"


def _write(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _cfg(system, ports, tag=False):
    """A MAME cfg whose <system name=*system*> sets *ports*: type -> {sequence type: sequence}."""
    attrs = ' tag=":IN0" mask="1" defvalue="0"' if tag else ""
    body = "".join(f'<port type="{kind}"{attrs}>'
                   + "".join(f'<newseq type="{t}">{s}</newseq>' for t, s in seqs.items()) + "</port>\n"
                   for kind, seqs in ports.items())
    return ('<?xml version="1.0"?>\n<mameconfig version="10">\n'
            f'<system name="{system}">\n<input>\n{body}</input>\n</system>\n</mameconfig>\n')


def _std(**ports):
    return {kind: {"standard": seq} for kind, seq in ports.items()}


def _cabinet(tmp_path, wheels=None, module=CASINO):
    """HyperSpin, RocketLauncher (the MAME module and its settings) and a MAME folder.
    *wheels*: wheel -> game names, every wheel on the MAME emulator."""
    wheels = wheels or {"Driving Games": ["outrun"], "Casino": ["mjcamera", "outrun"]}
    hs, rl, emus = tmp_path / "HyperSpin", tmp_path / "RocketLauncher", tmp_path / "Emulators"
    menu = "".join(f'<game name="{w}"/>' for w in wheels)
    _write(hs / "Databases" / "Main Menu" / "Main Menu.xml", f"<menu>{menu}</menu>")
    for wheel, games in wheels.items():
        xml = "".join(f'<game name="{g}"/>' for g in games)
        _write(hs / "Databases" / wheel / f"{wheel}.xml", f"<menu>{xml}</menu>")
        _write(rl / "Settings" / wheel / "Emulators.ini",
               f"[ROMS]\nDefault_Emulator={MAME}\nRom_Path=..\\Games\\{wheel}\n")
    _write(rl / "Settings" / "Global Emulators.ini",
           f"[{MAME}]\nEmu_Path=..\\Emulators\\MAME\\mame64.exe\nRom_Extension=zip\nModule=MAME.ahk\n")
    _write(rl / "Modules" / "MAME" / "MAME.ahk", "; RocketLauncher's MAME module\n")
    _write(rl / "Modules" / "MAME" / "MAME.ini", "[Settings]\nFullscreen=true\n" + module)
    folder = emus / "MAME"
    _write(folder / "mame64.exe", "not really MAME")
    _write(folder / "mame.ini", "rompath                   roms\ncfg_directory             cfg\n"
                                "ctrlrpath                 ctrlr\nctrlr                     \n")
    (folder / "cfg").mkdir(parents=True, exist_ok=True)
    (tmp_path / "Games").mkdir(exist_ok=True)
    config = Config(roms_dir=str(tmp_path / "Games"), hyperspin_dir=str(hs), rocketlauncher_dir=str(rl),
                    emulators_dir=str(emus))
    return config, folder


def _node(result, name):
    return next(c for c in result.children if c.name == name)


# ── the resolver ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("params, found", [
    ("-ctrlr panel -cfg_directory cfg\\casino", {"ctrlr": "panel", "cfg_directory": "cfg\\casino"}),
    ('-cfg_directory "cfg\\my wheel" -nofilter -CTRLR a -ctrlr b', {"cfg_directory": "cfg\\my wheel", "ctrlr": "b"}),
    ("-ctrlrpath ctrlr;more -ctrlr", {"ctrlrpath": "ctrlr;more"}),
    ("-bios single", {}),
    ("", {}),
])
def test_command_line_options_last_one_wins(params, found):
    assert coin_start._mame_params(params) == found


def test_wheel_options_come_from_the_wheels_module_section(tmp_path):
    wheels = {w: ["sf2"] for w in ("Casino", "MAME", "Driving Games", "Puzzle", "Shooters")}
    config, folder = _cabinet(tmp_path, wheels, module=(
        CASINO + "[MAME]\nStaticParameters=-ctrlr trackball\nParameters=-ctrlr gun -bios single\n"
                 "[Puzzle]\nStaticParameters=-cfg_directory CFG -ctrlr \"\"\n"))
    _write(tmp_path / "RocketLauncher" / "Modules" / "MAME" / "Driving Games.ini",
           "[Driving Games]\nStaticParameters=-cfg_directory \"cfg\\driving games\"\n")
    look = _RomLookup(tmp_path / "RocketLauncher")

    def own(system, exe="mame64.exe"):
        return coin_start.wheel_mame_options(look, folder, exe, system, MAME)

    assert own("Casino") == OWN
    assert own("MAME") == "-ctrlr gun"                                   # Parameters come last
    assert own("Driving Games") == '-cfg_directory "cfg\\driving games"'  # the module's per-wheel INI
    assert own("Puzzle") == ""                                           # what mame.ini says anyway
    assert own("Shooters") == ""                                         # no section of its own
    assert own("Nowhere") == ""                                          # no settings at all
    assert own("Casino", "Supermodel.exe") == ""


def test_a_relative_cfg_folder_is_mames_own(tmp_path):
    _config, folder = _cabinet(tmp_path)
    assert coin_start._mame_options(folder, "mame64.exe", OWN)["cfg_directory"] == "cfg\\casino"
    assert coin_start._mame_path("cfg\\casino", folder) == folder / "cfg" / "casino"
    assert coin_start._mame_options(folder, "mame64.exe")["cfg_directory"] == "cfg"


# ── doctor ──────────────────────────────────────────────────────────────────

def test_coin_start_reads_the_wheels_own_cfg_folder_and_ctrlr(tmp_path):
    config, folder = _cabinet(tmp_path)
    _write(folder / "cfg" / "outrun.cfg", _cfg("outrun", _std(COIN1="KEYCODE_5 OR JOYCODE_1_BUTTON9"), True))
    _write(folder / "cfg" / "mjcamera.cfg", _cfg("mjcamera", _std(COIN1="KEYCODE_5"), True))
    _write(folder / "cfg" / "casino" / "mjcamera.cfg", _cfg("mjcamera", _std(COIN1="JOYCODE_1_BUTTON9"), True))
    _write(folder / "ctrlr" / "panel.cfg", _cfg("default", _std(START1="JOYCODE_1_UNKNOWN_SWITCH")))
    result = health.check_coin_start(config)
    assert result.status == WARN
    assert result.detail == "2 of 3 MAME / Supermodel games can't take a coin or start from a key"
    # Driving Games reads mame.ini's cfg folder and finds nothing; only Casino is listed.
    assert [c.name for c in result.children] == [f"{MAME} ({OWN})"]
    casino = _node(result, f"{MAME} ({OWN})")
    assert casino.detail == "2 games on Casino"
    games = _node(casino, "games")
    assert games.detail.endswith(": mjcamera (Coin: joystick only)")
    assert "cfg\\casino\\<game>.cfg" in games.fix
    start = _node(casino, "ctrlr\\panel.cfg")
    assert start.status == WARN and start.detail.endswith("so 2 games without a binding of their own "
                                                          "can't start from any button")


def test_coin_start_without_own_options_is_unchanged(tmp_path):
    config, folder = _cabinet(tmp_path, module="")
    _write(folder / "cfg" / "casino" / "mjcamera.cfg", _cfg("mjcamera", _std(COIN1="JOYCODE_1_BUTTON9"), True))
    result = health.check_coin_start(config)
    assert (result.status, result.children) == (OK, [])
    assert result.detail == "2 MAME / Supermodel games: each can take a coin and start from a key"


def test_driving_keys_read_the_wheels_own_cfg_folder(tmp_path):
    config, folder = _cabinet(tmp_path)
    fine = {"P1_PEDAL2": {"increment": "KEYCODE_B"}}
    _write(folder / "cfg" / "outrun.cfg", _cfg("outrun", fine, True))
    _write(folder / "cfg" / "casino" / "outrun.cfg", _cfg("outrun", {"P1_PEDAL2": {"increment": "NONE"}}, True))
    _write(folder / "cfg" / "casino" / "default.cfg", _cfg("default", {"P1_PEDAL2": {"increment": "KEYCODE_B"}}))
    result = health.check_mame_driving_keys(config)
    assert result.status == WARN
    assert [c.name for c in result.children] == [f"{MAME} ({OWN})"]
    node = result.children[0]
    assert node.detail == "1 game with pedals on Casino"
    pedals = _node(node, "pedals")
    assert "outrun (P1 Pedal 2: NONE)" in pedals.detail
    assert "cfg\\casino\\<game>.cfg" in pedals.fix


def test_key_maps_list_the_wheels_own_cfg_folder(tmp_path):
    config, folder = _cabinet(tmp_path, wheels={"Driving Games": ["outrun"], "Casino": ["mjcamera"],
                                                "MAME": ["sf2"]},
                              module=CASINO + "[MAME]\nStaticParameters=-ctrlr panel\n")
    keys = _std(COIN1="KEYCODE_5", START1="KEYCODE_1")
    _write(folder / "cfg" / "default.cfg", _cfg("default", keys))
    _write(folder / "cfg" / "casino" / "default.cfg", "")        # MAME crashed saving it
    _write(folder / "ctrlr" / "panel.cfg", _cfg("default", keys))
    result = health.check_mame_key_maps(config)
    assert result.status == WARN
    assert result.detail == "1 of 1 MAME folder lost or can lose the panel's key map"
    # The MAME wheel's -ctrlr alone keeps mame.ini's cfg folder: not listed again.
    assert [c.name for c in result.children] == [f"{MAME} ({OWN}): {folder}"]
    [finding] = result.children[0].children
    assert finding.name == "cfg\\casino\\default.cfg"
    assert finding.detail.startswith("0 bytes: MAME crashed while saving it, so the next run ignores it, "
                                     "starts from only the map in ctrlr\\panel.cfg (the wheel's -ctrlr)")


def test_key_maps_without_own_options_are_unchanged(tmp_path):
    config, folder = _cabinet(tmp_path, module="")
    _write(folder / "cfg" / "casino" / "default.cfg", "")
    result = health.check_mame_key_maps(config)
    assert (result.status, result.children) == (OK, [])
    assert result.detail == "1 MAME folder: no key map lost or at risk"


# ── mame-inputs ─────────────────────────────────────────────────────────────

class _FakeMame:
    """Plays MAME and the lister plugin: records the command line and the cfgs it was given."""

    def __init__(self):
        self.calls = []
        self.cfgs_seen = []

    def __call__(self, args, cwd=None, **kwargs):
        from pathlib import Path

        work = Path(cwd)
        self.calls.append(list(args))
        self.cfgs_seen.append({p.name: p.read_text(encoding="utf-8") for p in (work / "cfg").iterdir()})
        game = args[1]
        (work / "out" / f"{game}.txt").write_text(f"# machine\t{game}\t\n# end\n", encoding="utf-8")
        return self

    def wait(self, timeout=None):
        return 0


def test_mame_inputs_runs_a_wheel_with_its_own_cfg_folder_and_ctrlr(tmp_path, monkeypatch):
    config, folder = _cabinet(tmp_path)
    _write(folder / "cfg" / "default.cfg", _cfg("default", _std(P1_JOYSTICK_UP="KEYCODE_UP")))
    _write(folder / "cfg" / "casino" / "default.cfg", _cfg("default", _std(P1_JOYSTICK_UP="KEYCODE_8")))
    _write(folder / "cfg" / "casino" / "mjcamera.cfg", _cfg("mjcamera", {}))
    groups = mi.wheel_groups(config)
    assert sorted((g.params, sorted(g.games)) for g in groups) == [("", ["outrun"]),
                                                                    (OWN, ["mjcamera", "outrun"])]
    keys, where = mi.stick_keys(folder, "mame64.exe", 1, OWN)
    assert "KEYCODE_8" in keys and where == "cfg\\casino\\default.cfg"

    fake = _FakeMame()
    monkeypatch.setattr(mi, "_running", lambda name: False)
    monkeypatch.setattr(mi.subprocess, "Popen", fake)
    monkeypatch.setattr(cli_module, "_cfg", lambda: config)
    result = CliRunner().invoke(cli_module.cli, ["mame-inputs", "--wheel", "Casino",
                                                 "--work-dir", str(tmp_path / "w")])
    assert result.exit_code == 0, result.output
    out = " ".join(result.output.split())
    assert f"The wheels' own MAME options (RocketLauncher's MAME module): {OWN}" in out
    assert [args[1] for args in fake.calls] == ["mjcamera", "outrun"]
    args = fake.calls[0]
    assert args[args.index("-ctrlr") + 1] == "panel"
    assert args[args.index("-ctrlrpath") + 1] == str(folder / "ctrlr")
    # MAME got the casino folder's default.cfg and game cfg, not cfg\'s.
    assert set(fake.cfgs_seen[0]) == {"default.cfg", "mjcamera.cfg"}
    assert "KEYCODE_8" in fake.cfgs_seen[0]["default.cfg"]


# ── ledblinky profiles ──────────────────────────────────────────────────────

def test_ledblinky_keymaps_read_the_wheels_own_cfg_folder_and_ctrlr(tmp_path):
    config, folder = _cabinet(tmp_path)
    _write(folder / "cfg" / "default.cfg", _cfg("default", _std(P1_BUTTON1="KEYCODE_A")))
    _write(folder / "cfg" / "casino" / "default.cfg", _cfg("default", _std(P1_BUTTON1="KEYCODE_B")))
    _write(folder / "cfg" / "casino" / "mjcamera.cfg", _cfg("mjcamera", _std(P1_BUTTON2="KEYCODE_C"), True))
    _write(folder / "ctrlr" / "panel.cfg", _cfg("default", _std(COIN1="KEYCODE_S")))
    resolver = lp.KeymapResolver(config)
    launcher = lp.Launcher(emulator=MAME, folder=folder, exe="mame64.exe")
    casino = resolver.for_launcher(launcher, "Casino", "mjcamera")
    assert casino.source == "MAME\\cfg\\casino"
    assert casino.get(1, "BUTTON1") == ["KEYCODE_B"] and casino.get(1, "BUTTON2") == ["KEYCODE_C"]
    assert casino.get(1, "COIN") == ["KEYCODE_S"]
    driving = resolver.for_launcher(launcher, "Driving Games", "mjcamera")
    assert driving.source == "MAME\\cfg"
    assert driving.get(1, "BUTTON1") == ["KEYCODE_A"] and driving.get(1, "COIN") == []
