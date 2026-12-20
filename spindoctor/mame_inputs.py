"""A MAME game's real inputs and keys, read from MAME itself.

MAME's files can't say which keys a game really uses.  ``-listxml`` counts a
game's buttons but doesn't say which ones it uses (a driving game can use
buttons 3 and 4 and not 1 and 2), and has no keys.  A game's cfg names only
the inputs whose keys differ from the default.  And a driver can give an
input a key of its own (``PORT_CODE``: Z, Space, Shift, Alt), which no cfg
names and ``default.cfg`` can't move.  :mod:`spindoctor.mame_pedals` and
:mod:`spindoctor.coin_start` read the files, so they can't see these.

So this starts MAME itself, one game at a time, with no window and no sound,
and a small Lua plugin (:data:`PLUGIN_LUA`).  When the game starts, after
MAME has applied ``default.cfg``, the ``ctrlr`` file and the game's own cfg,
the plugin writes every input of the game with the key sequences MAME will
really use, and quits MAME.  Then two checks run on that list
(:func:`check_controls`):

* **Off the panel:** a control whose keys are none the panel sends.  The
  panel's keys come from the cabinet's own setup: LEDBlinky's
  ``LEDBlinkyInputMap.xml`` (the buttons) plus the sticks' keys in that MAME
  folder's ``default.cfg`` (or MAME's own), or a list given by hand.
* **Shared:** one key alone (of the panel's, when they are known) on two
  different controls of the game, so one press does both.  Two inputs of one
  type and player are one control (MAME gives them one key on purpose).

Players beyond the panel's, and the operator's misc inputs (Service, Test,
Tilt, a bill acceptor...), needn't be on the panel; computer keyboards
(MAME's "keyboard" inputs), dip switches and settings are left out.

**Nothing is written into the emulator's folder.**  MAME runs in a new
temporary working folder with ``-noreadconfig`` and every folder it writes
(cfg, nvram, input, states, snapshots, diffs, comments) pointed there.  Each
game's cfg and ``default.cfg`` are *copied* there first, so whatever MAME
saves as it exits stays there.  The plugin and a ``boot.lua`` that starts
only it are written there too, so MAME's own plugins folder (which copies of
MAME often lack) is neither needed nor read.  The folder is deleted
afterwards.

While it runs, RocketLauncher won't start that MAME (it sees the same
program running), and a MAME already running stops the run.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .coin_start import _mame_cfg_root, _mame_options, _mame_path, _mame_positive_tokens

PLUGIN_NAME = "spindoctor_inputs"

#: The Lua plugin.  It is written into the temporary working folder only.
#: ``emu.register_start`` is used rather than ``register_periodic``, which
#: crashes MAME 0.214.  ``get`` reads both the old method form
#: (``manager:machine()``) and the property form MAME 0.227 moved to
#: (``manager.machine``).
PLUGIN_LUA = r"""-- license:BSD-3-Clause
-- SpinDoctor's MAME input lister.  `spindoctor mame-inputs` writes it into a
-- temporary working folder for one run; it is never installed in MAME's own
-- plugins folder.  When the machine starts (after default.cfg, the ctrlr file
-- and the machine's own cfg are applied) it writes every input, with the key
-- sequences MAME will really use, to out/<machine>.txt, then quits MAME.
local exports = {
	name = "spindoctor_inputs",
	version = "1",
	description = "SpinDoctor: list the machine's inputs and keys, then quit",
	license = "BSD-3-Clause",
	author = { name = "SpinDoctor" }
}

local done = false

-- MAME 0.227 turned many methods into properties (manager:machine() became
-- manager.machine); read either form.
local function get(obj, key)
	if obj == nil then return nil end
	local ok, value = pcall(function() return obj[key] end)
	if not ok then return nil end
	if type(value) == "function" then
		local called, result = pcall(value, obj)
		if called then return result end
		return nil
	end
	return value
end

local function clean(text)
	return (tostring(text):gsub("[\t\r\n]", " "))
end

local function tokens(input, field, seqtype)
	local ok, seq = pcall(function() return field:input_seq(seqtype) end)
	if not ok or seq == nil then return "?" end
	local ok2, text = pcall(function() return input:seq_to_tokens(seq) end)
	if ok2 and text ~= nil then return clean(text) end
	return "?"
end

local function dump()
	if done then return end
	done = true
	local machine = get(manager, "machine")
	local input = get(machine, "input")
	local ioport = get(machine, "ioport")
	local out = io.open("out/" .. emu.romname() .. ".txt", "w")
	if out ~= nil then
		local named, description = pcall(function() return emu.gamename() end)
		out:write("# spindoctor-mame-inputs\t1\n")
		out:write("# machine\t" .. clean(emu.romname()) .. "\t" .. (named and clean(description) or "") .. "\n")
		local ok, err = pcall(function()
			for tag, port in pairs(get(ioport, "ports")) do
				for name, field in pairs(get(port, "fields")) do
					local class = tostring(get(field, "type_class"))
					if class ~= "dipswitch" and class ~= "config" then
						local ftype = get(field, "type")
						local player = get(field, "player") or 0
						local line = clean(tag) .. "\t" .. clean(name) .. "\t" .. tostring(ftype) .. "\t" .. class .. "\t" .. tostring(player + 1)
						if get(field, "is_analog") then
							line = line .. "\tA\tstd=" .. tokens(input, field, "standard")
								.. "\tinc=" .. tokens(input, field, "increment")
								.. "\tdec=" .. tokens(input, field, "decrement")
						else
							line = line .. "\tD\tstd=" .. tokens(input, field, "standard")
						end
						if get(field, "enabled") == false then line = line .. "\toff" end
						local kok, kind = pcall(function() return ioport:input_type_to_token(ftype, player) end)
						if kok and kind ~= nil and kind ~= "" then line = line .. "\tkind=" .. clean(kind) end
						out:write(line .. "\n")
					end
				end
			end
		end)
		if not ok then out:write("# error\t" .. clean(err) .. "\n") end
		out:write("# end\n")
		out:close()
	end
	machine:exit()
end

function exports.startplugin()
	if emu.add_machine_reset_notifier ~= nil then
		exports.subscription = emu.add_machine_reset_notifier(dump)
	else
		emu.register_start(dump)
	end
end

return exports
"""

#: MAME runs ``boot.lua`` from its plugins path to start the plugins.  This
#: one starts only the lister, so nothing is needed from MAME's own plugins
#: folder, which copies of MAME often lack.
BOOT_LUA = r"""-- license:BSD-3-Clause
-- SpinDoctor's boot.lua for one `mame-inputs` run: starts only the input lister.
package.path = "plugins/?.lua;plugins/?/init.lua;" .. package.path
local lister = require("spindoctor_inputs")
lister.startplugin()
"""

PLUGIN_JSON = """{
	"plugin": {
		"name": "spindoctor_inputs",
		"description": "SpinDoctor: list the machine's inputs and keys, then quit",
		"version": "1",
		"author": "SpinDoctor",
		"type": "plugin",
		"start": "false"
	}
}
"""

# Folders MAME writes, each pointed into the working folder.
_WRITE_DIRS = (("-cfg_directory", "cfg"), ("-nvram_directory", "nvram"),
               ("-input_directory", "inp"), ("-state_directory", "sta"),
               ("-snapshot_directory", "snap"), ("-diff_directory", "diff"),
               ("-comment_directory", "comments"))

# MAME's exit codes (emu/main.h) in words.
_EXIT_CODES = {1: "failed validity checks", 2: "missing ROM files", 3: "fatal error",
               4: "device error", 5: "no such machine",
               6: "an option this MAME doesn't know: too old for the lister", 7: "not a ROM set"}

# MAME's own keys for each player's stick (src/emu/inpttype.ipp); players
# 5 and up have none.
_BUILT_IN_STICKS = {
    1: ("KEYCODE_UP", "KEYCODE_DOWN", "KEYCODE_LEFT", "KEYCODE_RIGHT"),
    2: ("KEYCODE_R", "KEYCODE_F", "KEYCODE_D", "KEYCODE_G"),
    3: ("KEYCODE_I", "KEYCODE_K", "KEYCODE_J", "KEYCODE_L"),
    4: ("KEYCODE_8_PAD", "KEYCODE_2_PAD", "KEYCODE_4_PAD", "KEYCODE_6_PAD"),
}
_DIRECTIONS = ("UP", "DOWN", "LEFT", "RIGHT")
_CODE = re.compile(r"^(?:KEYCODE|JOYCODE|MOUSECODE|GUNCODE)_\w+$")
# "misc" inputs belong to no player: Coin and Start, but also a driver's own
# inputs (a "Gear Shift" on Space, say) and the operator's.  The operator's
# needn't be on the panel; they still count when they share a key.
_OPERATOR = re.compile(r"\b(?:service|test|tilt|memory|reset|volume|book-?keeping|door|"
                       r"analy[sz]er|diagnostics?|meter|audit|setup|power|attendant|"
                       r"operator|debug|freeze|bill)\b", re.IGNORECASE)
# A misc input's player, from its name: "Coin 3", "3 Players Start", "Start 2", "P2 ...".
_MISC_PLAYER = re.compile(r"^p(\d+)\b|\bcoin\s*(\d+)\b|\b(\d+)\s*players?\s+start\b|\bstart\s*(\d+)\b",
                          re.IGNORECASE)
_SET_NAME = re.compile(r"^[A-Za-z0-9_]{1,32}$")


def key_name(code: str) -> str:
    """``KEYCODE_LALT`` -> ``LALT``; other codes unchanged."""
    return code[len("KEYCODE_"):] if code.startswith("KEYCODE_") else code


def alternatives(seq: str) -> list[list[str]]:
    """The positive codes of each ``OR`` alternative; ``NONE`` / ``DEFAULT`` / "" give none."""
    out = []
    for alt in " ".join(seq.split()).upper().split(" OR "):
        tokens = [t for t in _mame_positive_tokens(alt.split()) if t not in ("NONE", "DEFAULT", "?")]
        if tokens:
            out.append(tokens)
    return out


# ── the list MAME writes ──────────────────────────────────────────────────────

@dataclass
class Control:
    """One input of a running game, with the sequences MAME uses for it."""
    tag: str                      # port tag, e.g. ":IN0"
    name: str                     # as MAME shows it, e.g. "P1 Pedal 2"
    type: str                     # MAME's input type number (the same within one build)
    cls: str                      # "controller", "misc" or "keyboard"
    player: int                   # 1-based
    analog: bool
    seqs: dict[str, str]          # "standard" / "increment" / "decrement" -> tokens
    enabled: bool = True          # False: switched off by a dip switch (PORT_CONDITION)
    kind: str = ""                # e.g. "P1_PEDAL2", when MAME can name it (0.227+)

    @property
    def identity(self) -> tuple[str, int]:
        """Inputs of one type and player are one control: MAME gives them one key on purpose."""
        return (self.type, self.player)

    def seq_types(self) -> tuple[str, ...]:
        """Keys press a button through its standard sequence, an analog control through inc / dec."""
        return ("increment", "decrement") if self.analog else ("standard",)


@dataclass
class Dump:
    """What the plugin wrote for one game."""
    game: str
    description: str = ""
    controls: list[Control] = field(default_factory=list)
    complete: bool = False        # the plugin reached its end marker
    error: str = ""               # an error the plugin caught


def parse_dump(text: str, game: str = "") -> Dump:
    """Read the plugin's tab-separated list (see :data:`PLUGIN_LUA`)."""
    dump = Dump(game=game)
    for line in text.splitlines():
        if line.startswith("#"):
            parts = line[1:].strip().split("\t")
            if parts[0] == "machine":
                dump.game = parts[1] if len(parts) > 1 and parts[1] else dump.game
                dump.description = parts[2] if len(parts) > 2 else ""
            elif parts[0] == "error":
                dump.error = "\t".join(parts[1:])
            elif parts[0] == "end":
                dump.complete = True
            continue
        parts = line.rstrip("\r\n").split("\t")
        if len(parts) < 7 or parts[5] not in ("A", "D"):
            continue
        tag, name, kind, cls, player = parts[:5]
        seqs, flags = {}, set()
        for part in parts[6:]:
            if "=" in part:
                key, value = part.split("=", 1)
                seqs[key] = value
            else:
                flags.add(part)
        named = seqs.pop("kind", "")
        try:
            number = int(player)
        except ValueError:
            number = 1
        dump.controls.append(Control(
            tag=tag, name=name, type=kind, cls=cls, player=number, analog=parts[5] == "A",
            seqs={"standard": seqs.get("std", ""), "increment": seqs.get("inc", ""),
                  "decrement": seqs.get("dec", "")},
            enabled="off" not in flags, kind=named))
    return dump


# ── the panel ─────────────────────────────────────────────────────────────────

@dataclass
class Panel:
    """The codes a cabinet's panel can send, and for how many players."""
    codes: frozenset
    players: int
    source: str


def parse_panel_keys(text: str, players: int = 0) -> Panel:
    """A hand-made list: ``A,B,C`` or ``KEYCODE_A KEYCODE_LCONTROL JOYCODE_1_BUTTON1``."""
    codes = set()
    for item in re.split(r"[\s,;|]+", text.strip()):
        if not item:
            continue
        code = item.upper()
        if not _CODE.match(code):
            code = "KEYCODE_" + code
        if not _CODE.match(code):
            raise ValueError(f"not a MAME key name: {item}")
        codes.add(code)
    return Panel(frozenset(codes), players or 2, "--panel-keys")


def stick_keys(folder: Path, exe: str, players: int, params: str = "") -> tuple[set, str]:
    """Single keys of players 1..*players*' sticks, as that MAME folder has them.

    The ``ctrlr`` file's ``default`` section, then ``default.cfg``'s, then
    MAME's own keys; a direction a file names replaces MAME's.  *params*: a
    wheel's own MAME parameters (:func:`spindoctor.coin_start.wheel_mame_options`).
    """
    seqs: dict[str, str] = {}
    for player, keys in _BUILT_IN_STICKS.items():
        for direction, key in zip(_DIRECTIONS, keys):
            seqs[f"P{player}_JOYSTICK_{direction}"] = key
    ini = _mame_options(folder, exe, params)
    sources = []
    files = []
    ctrlr = ini.get("ctrlr", "")
    if ctrlr and ctrlr.lower() != "none":
        for base in (ini.get("ctrlrpath") or "ctrlr").split(";"):
            d = _mame_path(base, folder)
            if d is not None and (d / f"{ctrlr}.cfg").is_file():
                files.append((d / f"{ctrlr}.cfg", f"{base.strip()}\\{ctrlr}.cfg"))
                break
    cfg_label = ini.get("cfg_directory") or "cfg"
    cfg_dir = _mame_path(cfg_label, folder)
    if cfg_dir is not None and (cfg_dir / "default.cfg").is_file():
        files.append((cfg_dir / "default.cfg", f"{cfg_label}\\default.cfg"))
    for path, label in files:
        root = _mame_cfg_root(path)
        if root is None:
            continue
        found = False
        for system in root.iter("system"):
            if (system.get("name") or "").lower() != "default":
                continue
            for port in system.iter("port"):
                kind = port.get("type") or ""
                if port.get("tag") is not None or kind not in seqs:
                    continue
                for node in port.findall("newseq"):
                    if (node.get("type") or "standard").lower() == "standard":
                        seqs[kind] = " ".join((node.text or "").split())
                        found = True
        if found:
            sources.append(label)
    keys = set()
    for player in range(1, players + 1):
        for direction in _DIRECTIONS:
            for alt in alternatives(seqs.get(f"P{player}_JOYSTICK_{direction}", "")):
                if len(alt) == 1 and alt[0].startswith("KEYCODE_"):
                    keys.add(alt[0])
    return keys, (" and ".join(sources) if sources else "MAME's defaults")


def panel_from_input_map(ledblinky_dir: str, folder: Path, exe: str,
                         players: int = 0, params: str = "") -> Optional[Panel]:
    """LEDBlinky's input map (the buttons) plus the sticks' keys in *folder*; None without a map.

    The panel has as many players as the map's labels name (``P1B1``,
    ``P2START``...), unless *players* is given.
    """
    from .ledblinky_profiles import INPUT_MAP_NAME, load_panel

    if not ledblinky_dir or not (Path(ledblinky_dir) / INPUT_MAP_NAME).is_file():
        return None
    try:
        mapped = load_panel(Path(ledblinky_dir))
    except OSError:
        return None
    codes = {c.upper() for c in mapped if _CODE.match(c.upper())}
    if not players:
        numbers = [int(m.group(1)) for label in mapped.values()
                   for m in [re.match(r"^P(\d+)", label, re.IGNORECASE)] if m]
        players = max(numbers) if numbers else 2
    sticks, where = stick_keys(folder, exe, players, params)
    return Panel(frozenset(codes | sticks), players,
                 f"{INPUT_MAP_NAME} (buttons) and {where} (sticks), players 1-{players}")


# ── the checks ────────────────────────────────────────────────────────────────

@dataclass
class OffPanel:
    """A control whose keys are none the panel sends."""
    control: Control
    seq_type: str
    keys: list[str]


@dataclass
class Shared:
    """Keys that press two or more different controls of one game."""
    keys: list[str]
    controls: list[Control]


@dataclass
class GameInputs:
    """One game's controls, and what the checks found."""
    game: str
    description: str
    controls: list[Control]
    off_panel: list[OffPanel] = field(default_factory=list)
    shared: list[Shared] = field(default_factory=list)
    device_only: list[Control] = field(default_factory=list)   # a joystick, mouse or gun, no key
    unbound: list[Control] = field(default_factory=list)       # nothing at all
    other_players: int = 0        # controls of players the panel doesn't have

    @property
    def problems(self) -> bool:
        return bool(self.off_panel or self.shared)


def player_control(c: Control) -> bool:
    """Inputs a player presses: controls, plus misc inputs that aren't the operator's."""
    return c.enabled and (c.cls == "controller" or (c.cls == "misc" and not _OPERATOR.search(c.name)))


def panel_player(c: Control) -> int:
    """The player a control belongs to; a misc input (MAME gives it none) by its name, else 1."""
    if c.cls != "misc":
        return c.player
    match = _MISC_PLAYER.search(c.name)
    return int(next(g for g in match.groups() if g)) if match else 1


def checked_controls(controls: list[Control]) -> list[Control]:
    """Controls and misc inputs that are switched on; computer keyboards and settings left out."""
    return [c for c in controls if c.enabled and c.cls in ("controller", "misc")]


def check_controls(game: str, controls: list[Control], panel: Optional[Panel],
                   description: str = "") -> GameInputs:
    """Off-panel controls (when *panel* is known) and keys shared by two controls."""
    found = GameInputs(game=game, description=description, controls=controls)
    checked = checked_controls(controls)

    if panel is not None:
        seen: set = set()
        for c in checked:
            if not player_control(c):
                continue
            if panel_player(c) > panel.players:
                found.other_players += 1
                continue
            if c.identity in seen:
                continue  # one control declared in two ports: report it once
            seen.add(c.identity)
            seqs = [(t, alternatives(c.seqs.get(t, ""))) for t in c.seq_types()]
            if not any(alts for _, alts in seqs):
                found.unbound.append(c)
                continue
            device = False
            for seq_type, alts in seqs:
                if not alts or any(all(t in panel.codes for t in alt) for alt in alts):
                    continue
                keys = []
                for alt in alts:
                    if all(t.startswith("KEYCODE_") for t in alt):
                        keys.extend(t for t in alt if t not in panel.codes and t not in keys)
                if keys:
                    found.off_panel.append(OffPanel(c, seq_type, keys))
                else:
                    device = True
            if device and not any(o.control is c for o in found.off_panel):
                found.device_only.append(c)

    # One key alone (a combination, or a NOT term, is a different press).  With
    # a known panel, only keys it sends: the rest are reported as off the panel.
    users: dict[str, dict[tuple[str, int], Control]] = {}
    for c in checked:
        for seq_type in c.seq_types():
            for alt in alternatives(c.seqs.get(seq_type, "")):
                if len(alt) != 1:
                    continue
                code = alt[0]
                if panel is not None:
                    if code not in panel.codes:
                        continue
                elif not code.startswith("KEYCODE_"):
                    continue
                users.setdefault(code, {}).setdefault(c.identity, c)
    groups: dict[tuple, Shared] = {}
    for code in sorted(users):
        if len(users[code]) < 2:
            continue
        ids = tuple(sorted(users[code]))
        if ids in groups:
            groups[ids].keys.append(code)
        else:
            groups[ids] = Shared([code], sorted(users[code].values(), key=_order))
    found.shared = list(groups.values())
    return found


def _order(c: Control) -> tuple:
    return (c.player, c.cls != "controller", c.name.lower())


def sorted_controls(controls: list[Control]) -> list[Control]:
    """Player by player, controls before misc, by name."""
    return sorted(controls, key=_order)


def keys_text(c: Control) -> str:
    """A control's keys in short form, e.g. ``LALT`` or ``inc RIGHT / dec LEFT``."""
    def one(seq_type):
        alts = alternatives(c.seqs.get(seq_type, ""))
        return " or ".join(" ".join(key_name(t) for t in alt) for alt in alts) or "none"
    if not c.analog:
        return one("standard")
    return f"inc {one('increment')} / dec {one('decrement')}"


# ── running MAME ──────────────────────────────────────────────────────────────

class MameBusy(RuntimeError):
    """That MAME program is already running (a game is being played)."""


@dataclass
class RunResult:
    game: str
    state: str                    # "ok", "timeout", "no output" or "exit N (...)"
    dump: Optional[Dump] = None


def valid_set_name(name: str) -> bool:
    """A MAME short name: letters, digits and underscores (never an option or a path)."""
    return bool(_SET_NAME.match(name))


def _running(exe_name: str) -> bool:
    """Is a program with this file name running?  False when Windows can't be asked."""
    if sys.platform != "win32":
        return False
    try:
        from ._win32 import list_processes
        return any(p.name.lower() == exe_name.lower() for p in list_processes())
    except Exception:
        return False


class MameRunner:
    """Runs one MAME build game by game in a temporary working folder.

    Use as a context manager: the folder is made on entry and deleted on
    exit (unless *keep*).  *work_parent* is where that folder is made (the
    system's temp folder by default); it may not be inside MAME's folder.
    *params*: a wheel's own MAME parameters
    (:func:`spindoctor.coin_start.wheel_mame_options`): its cfg folder's
    files are copied and its ctrlr file is passed.
    """

    def __init__(self, exe: Path, rompaths: Optional[list[str]] = None,
                 work_parent: Optional[Path] = None, timeout: float = 60.0, keep: bool = False,
                 params: str = ""):
        self.exe = Path(exe).resolve()
        self.folder = self.exe.parent
        self.extra_rompaths = list(rompaths or [])
        self.work_parent = work_parent
        self.timeout = timeout
        self.keep = keep
        self.work: Optional[Path] = None
        ini = _mame_options(self.folder, self.exe.name, params)
        self.cfg_label = ini.get("cfg_directory") or "cfg"
        self.cfg_dir = _mame_path(self.cfg_label, self.folder)
        self.rompath = self._rompath(ini)
        self.ctrlr_args: list[str] = []
        ctrlr = ini.get("ctrlr", "")
        if ctrlr and ctrlr.lower() != "none":
            dirs = [d for d in (_mame_path(b, self.folder) for b in (ini.get("ctrlrpath") or "ctrlr").split(";"))
                    if d is not None]
            if dirs:
                self.ctrlr_args = ["-ctrlrpath", ";".join(str(d) for d in dirs), "-ctrlr", ctrlr]

    def _rompath(self, ini: dict) -> str:
        out: list[str] = []
        for value in self.extra_rompaths + (ini.get("rompath") or "roms").split(";"):
            value = value.strip().strip('"')
            if not value:
                continue
            path = _mame_path(value, self.folder)
            text = str(path) if path is not None else value
            if text.lower() not in (o.lower() for o in out):
                out.append(text)
        return ";".join(out)

    def __enter__(self) -> MameRunner:
        parent = Path(self.work_parent) if self.work_parent else Path(tempfile.gettempdir())
        if _inside(parent, self.folder):
            raise ValueError(f"the working folder can't be inside MAME's folder ({self.folder})")
        parent.mkdir(parents=True, exist_ok=True)
        self.work = Path(tempfile.mkdtemp(prefix="spindoctor-mame-inputs-", dir=str(parent)))
        for _, name in _WRITE_DIRS:
            (self.work / name).mkdir()
        (self.work / "out").mkdir()
        plugin = self.work / "plugins" / PLUGIN_NAME
        plugin.mkdir(parents=True)
        (plugin / "init.lua").write_text(PLUGIN_LUA, encoding="utf-8")
        (plugin / "plugin.json").write_text(PLUGIN_JSON, encoding="utf-8")
        (self.work / "plugins" / "boot.lua").write_text(BOOT_LUA, encoding="utf-8")
        return self

    def __exit__(self, *exc) -> None:
        if self.work is not None and not self.keep:
            shutil.rmtree(str(self.work), ignore_errors=True)

    def command(self, game: str) -> list[str]:
        """The command line for *game* (MAME's working folder is :attr:`work`)."""
        args = [str(self.exe), game, "-noreadconfig", "-rompath", self.rompath]
        args += self.ctrlr_args
        for option, name in _WRITE_DIRS:
            args += [option, name]
        args += ["-pluginspath", "plugins", "-video", "none", "-sound", "none", "-nothrottle",
                 "-skip_gameinfo", "-seconds_to_run", "30"]
        return args

    def _fresh_cfgs(self, game: str) -> None:
        cfg = self.work / "cfg"
        for entry in cfg.iterdir():
            if entry.is_file():
                entry.unlink()
        if self.cfg_dir is None:
            return
        for name in ("default.cfg", f"{game}.cfg"):
            source = _find_case_insensitive(self.cfg_dir, name)
            if source is not None:
                shutil.copyfile(str(source), str(cfg / name.lower()))

    def run(self, game: str) -> RunResult:
        """Start *game*, wait for the plugin's list, and read it."""
        if self.work is None:
            raise RuntimeError("use MameRunner as a context manager")
        if not valid_set_name(game):
            return RunResult(game, "not a MAME set name")
        if _running(self.exe.name):
            raise MameBusy(f"{self.exe.name} is already running; close it and run this again")
        self._fresh_cfgs(game.lower())
        out = self.work / "out"
        for entry in out.iterdir():
            entry.unlink()
        kwargs = {}
        if sys.platform == "win32":
            info = subprocess.STARTUPINFO()
            info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            info.wShowWindow = 0                      # SW_HIDE
            kwargs = {"startupinfo": info, "creationflags": 0x08000000}  # CREATE_NO_WINDOW
        proc = subprocess.Popen(self.command(game), cwd=str(self.work), stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kwargs)
        try:
            code = proc.wait(timeout=self.timeout)
        except subprocess.TimeoutExpired:
            _stop(proc)
            return RunResult(game, "timeout")
        except BaseException:
            _stop(proc)  # Ctrl+C: never leave a MAME running
            raise
        files = sorted(out.glob("*.txt"))
        if not files:
            if not code:
                return RunResult(game, "no output (MAME didn't run the plugin; old builds can't)")
            why = _EXIT_CODES.get(code, "")
            return RunResult(game, f"exit {code}" + (f" ({why})" if why else ""))
        dump = parse_dump(files[0].read_text(encoding="utf-8", errors="replace"), game)
        if not dump.complete:
            return RunResult(game, "incomplete list", dump)
        if dump.error:
            return RunResult(game, "plugin error", dump)
        if dump.controls and all(c.seqs.get("standard") == "?" for c in dump.controls):
            return RunResult(game, "no keys in the list (this MAME's Lua can't read them)", dump)
        return RunResult(game, "ok", dump)


def _stop(proc) -> None:
    proc.kill()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def _inside(path: Path, folder: Path) -> bool:
    try:
        Path(os.path.abspath(str(path))).relative_to(Path(os.path.abspath(str(folder))))
        return True
    except ValueError:
        return False


def _find_case_insensitive(folder: Path, name: str) -> Optional[Path]:
    exact = folder / name
    if exact.is_file():
        return exact
    try:
        with os.scandir(folder) as it:
            for entry in it:
                if entry.name.lower() == name.lower() and entry.is_file():
                    return Path(entry.path)
    except OSError:
        pass
    return None


# ── which games, with which MAME ──────────────────────────────────────────────

@dataclass
class MameGroup:
    """Games one MAME program runs, and the ROM folders RocketLauncher gives it."""
    exe: Path
    emulators: list[str] = field(default_factory=list)
    games: dict[str, tuple[str, list[str]]] = field(default_factory=dict)  # lower -> (name, wheels)
    rompaths: list[str] = field(default_factory=list)
    params: str = ""              # the wheels' own cfg folder / ctrlr file ("" = mame.ini's)


def wheel_groups(config, wheels: Optional[list[str]] = None) -> list[MameGroup]:
    """MAME games on the Main Menu's visible wheels (all, or only *wheels*), by MAME program.

    Follows each wheel's ``Default_Emulator`` and ``Games.ini`` overrides as
    ``doctor``'s MAME checks do; MESS console wheels are skipped.  Each
    group's ROM folders are its wheels' ``Rom_Path`` (and the systems their
    ``Games.ini`` sends games to), as RocketLauncher's MAME module passes them.
    Wheels the module gives their own ``-cfg_directory`` or ``-ctrlr`` get a
    group of their own.
    """
    from .health import _mame_wheel_games
    from .rl_rom_paths import _RomLookup, _resolve_rom_path

    wanted = {w.lower() for w in wheels} if wheels else None
    rl = _RomLookup(Path(config.rocketlauncher_dir))
    out = []
    for (folder, _exe, own), g in _mame_wheel_games(config).items():
        games = {k: (name, [w for w in on if wanted is None or w.lower() in wanted])
                 for k, (name, on) in g["games"].items()}
        games = {k: v for k, v in games.items() if v[1]}
        if not games:
            continue
        group = MameGroup(exe=folder / g["exe"], emulators=list(g["emulators"]), games=games,
                          params=own)
        systems: list[str] = []
        for _, on in games.values():
            for wheel in on:
                if wheel not in systems:
                    systems.append(wheel)
                for _emu, other in rl.game_overrides(wheel).values():
                    if other and other not in systems:
                        systems.append(other)
        for system in systems:
            found = rl.system(system)
            if not found:
                continue
            _ini, section, data = found
            for element in data[section].get("rom_path", "").split("|"):
                path = _resolve_rom_path(element.strip(), rl.rl_dir) if element.strip() else None
                if path is not None and str(path) not in group.rompaths:
                    group.rompaths.append(str(path))
        out.append(group)
    return out
