"""The GUI and the CLI must stay one product.

* Every CLI command is something a GUI button sends (as observed in
  ``tests/gui_baseline.json``, which the contract test keeps true), a command
  line that ``gui.py`` writes for a window or a list, or a cabinet helper the
  GUI installs onto HyperSpin's Toolkit wheel or Startup Script. ``NO_BUTTON``
  names the few that are commands only, by choice.
* The GUI runs ``spindoctor`` only, not the standalone ``spindoctor-fav`` /
  ``-recent`` / ``-stats`` programs that repeat CLI commands.
* ``gui.py`` imports from the backend only what a window needs (constants,
  formatting, app settings and process plumbing). Anything else means the
  GUI does work itself, beside the CLI, and the two drift apart.

Each rule has a list of today's exceptions. The lists can only shrink: an
entry that stops being needed fails the test until it is removed.
"""
from __future__ import annotations

import ast
import itertools
import json
import re
import shlex
from pathlib import Path

import click

from spindoctor import toolkit_helpers
from spindoctor.cli import cli
from tests.harness.baseline import BASELINE

GUI_SOURCE = Path(__file__).resolve().parents[1] / "spindoctor" / "gui.py"

# CLI commands no GUI button sends yet.
GUI_GAPS = {
    "boot-intros list",
    "boot-intros off", "boot-intros on", "cleanup categories",
    "config init", "emulator-title list", "fav clear",
    "game list", "game move", "game move-down", "game move-up", "game sort",
    "generate-media fonts", "generate-media stages", "generate-media tidy", "ignore clear",
    "introvideo list", "ledblinky admin-buttons set",
    "ledblinky admin-leds add", "ledblinky admin-leds randomize", "ledblinky admin-leds remove",
    "ledblinky admin-leds show",
    "ledblinky colors list",
    "mainmenu down", "mainmenu edit", "mainmenu hide",
    "mainmenu reorder", "mainmenu set-order", "mainmenu show", "mainmenu up", "mame-inputs",
    "pc-rename", "recent clear", "self-doctor", "stats-report clear-wheel",
    "theme-apply", "theme-scan",
}

# Commands that have no button on purpose, and what to use instead. Console runs them all.
NO_BUTTON = {
    "fav sync": "a refresh of the Favorites wheel does it first",
    "backup info": "the restore window shows what is in a backup",
    "ignore list": "Maintenance lists the ignored games",

    "repath-system": "Fix paths on Migration does it for the whole library",
}

# Standalone programs the GUI still runs instead of the matching CLI command.
STANDALONE_GAPS = {"spindoctor-fav", "spindoctor-recent", "spindoctor-stats"}

# Backend names gui.py may import: what a window needs, not work the CLI does.
ALLOWED_IMPORTS = {
    # Parts that the pages are built from: widgets, no work.
    "gui_parts:Fold", "gui_parts:Table", "gui_parts:menu_button", "gui_parts:LoginTask", "gui_parts:day_and_time",
    "gui_parts:name_list", "gui_parts:pick_names",
    ":__app_name__", ":__version__", ":update_check",
    "_errors:humanize_oserror", "_utils:format_bytes", "_utils:numbered_path_key",
    "_runtime:TOOL_MODULES", "_runtime:WORKER_FLAG", "_runtime:dispatch_worker", "_runtime:ensure_worker_stdio",
    "_runtime:frozen_tool_command", "_runtime:missing_exe_guard", "_runtime:remember_exe",
    "_runtime:stop_worker",
    "_runtime:tool_command_text", "_singleton:SingletonLock", "_singleton:default_lock_path",
    # The GUI's own settings (window size, UI scale) live in the config file.
    "config:CONFIG_DIR", "config:CONFIG_FILE", "config:Config", "config:load_config", "config:save_config",
    "config:reset_override_cache",
    # Which of Setup's boxes take a file, and which folders are required.
    "config:FILE_SETTINGS", "config:REQUIRED_FOLDERS",
    # What History lists: the runs it keeps on disk, and the undo records (read only; `spindoctor undo` undoes them).
    ":run_history", ":undo_records",
    # The wheels a list of systems leaves out, and the parts a page is built from.
    "_wheels:systems_with_games", "gui_parts:Table", "gui_parts:menu_button",
    # What Games says a PC game starts and a scan finds (read only), what the rename question asks about (the command's
    # own plan, before it runs), and the row order a sort shows before it is saved.
    "pc_setup:PcSetup", "pc_setup:scan_wheel", ":pc_setup", "edit:plan_rename", "database:game_sort_key",
    # The widgets pages are built from, and the window titles a system's settings start from.
    "gui_parts:Fold", "gui_parts:Table", "gui_parts:menu_button", "rocketlauncher:EMULATOR_WINDOW_TITLES",
    # Reading what a check found back from its output, a free name for a saved file, and the folder to open.
    "_findings:COMMAND_PAGE", "_findings:Finding", "_findings:attention_lines", "_findings:read_attention",
    "_utils:unique_path", "audit:system_rom_folders",
    # The parts pages are built from, and the free space shown beside the backup folder.
    "_utils:free_bytes",
    # Constants and argument formatting for command lines the GUI builds.
    # Whether a stopped recording can go on (read only), to offer Continue.
    ":gamecapture",
    "gamecapture:split_keys", "lightgun:demulshooter_default_targets", "scraper:extract_steam_app_id",
    "scraper:_fmt_duration", "scraper:MetadataError", "introvideo:IntroVideoError", "toolkit_helpers:HELPERS",
    "_wheels:DEFAULT_SYNTHETIC_NAMES", "startup_wait:MAX_MINUTES",
    "introvideo:VIDEO_EXTENSIONS", "playtime:format_duration",
    # Widgets, not work.
    "gui_parts:Fold", "gui_parts:Table",
}

# Backend imports through which the GUI still does work beside the CLI.
IMPORT_GAPS = {
    ":_testrun", ":autostart", ":curate", ":gametest", ":genmedia", ":idle_tour", ":introvideo",
    ":ledblinky", ":mainmenu", ":themes", ":titleart", ":wheel_start", "boot_intros:survey",
    "config:get_game_override", "config:get_system_overrides", "config:get_systems", "database:find_database",
    "database:load_database", "idle_tour:settings_location", "introvideo:list_videos",
    "introvideo:target_problem",
    "rocketlauncher:list_exe_candidates", "romutils:similarity", "scraper:SteamClient",
    # Repairs the files of the refresh at login when the GUI starts after an upgrade, like introvideo.
    ":autorefresh",
    # Cabinet tools box (#799): helper lists and status read in-process; needs an install-tools --json status.
    "toolkit_helpers:STARTUP_HELPERS", "toolkit_helpers:WHEEL_HELPERS", "toolkit_status:NOT_INSTALLED",
    "toolkit_status:statuses",
}

_ALIASES = {"spindoctor-fav": "fav", "spindoctor-recent": "recent", "spindoctor-stats": "stats-report"}


def _leaf_commands():
    leaves = []

    def walk(command, path):
        if isinstance(command, click.Group):
            for name, sub in command.commands.items():
                if not getattr(sub, "hidden", False):
                    walk(sub, path + [name])
        else:
            leaves.append(" ".join(path))

    walk(cli, [])
    return leaves


def _sent_command_lines():
    pinned = json.loads(BASELINE.read_text(encoding="utf-8"))
    for states in pinned["buttons"].values():
        for entry in states.values():
            for command in entry.get("commands", []):
                yield command["run"]


def _command_of(line, leaves):
    tokens = shlex.split(line)
    words = (_ALIASES[tokens[0]].split() if tokens[0] in _ALIASES else []) + tokens[1:]
    matches = [leaf for leaf in leaves if words[:len(leaf.split())] == leaf.split()]
    return max(matches, key=lambda leaf: len(leaf.split()), default=None)


def _helper_commands():
    found = set()
    for helper in toolkit_helpers.HELPERS:
        found.update("toolkit " + m.group(1) for m in re.finditer(r"toolkit ([a-z0-9-]+)", helper.body()))
    # A merged helper's command stays for the .bat files already installed; the
    # GUI offers the helper that took over its work.
    found.update("toolkit " + h.key for h in toolkit_helpers.merged_into(h.name for h in toolkit_helpers.HELPERS))
    return found


def _commands_in_the_source():
    """Command lines that gui.py writes as lists, such as ``["curate", ...]``: also those
    of windows, and of lists that a page fills by itself, which no button press reaches."""
    for node in ast.walk(ast.parse(GUI_SOURCE.read_text(encoding="utf-8"))):
        if isinstance(node, ast.List):
            words = list(itertools.takewhile(lambda word: isinstance(word, ast.Constant), node.elts))
            if words and all(isinstance(word.value, str) for word in words):
                yield shlex.join(["spindoctor", *(word.value for word in words)])


def _shrinking(name, gaps, actual_missing, what):
    new = sorted(actual_missing - gaps)
    closed = sorted(gaps - actual_missing)
    problems = ["{} {}".format(what, item) for item in new]
    problems += ["{} is covered now: remove it from {}".format(item, name) for item in closed]
    return problems


def test_every_cli_command_has_a_gui_path():
    leaves = _leaf_commands()
    sent = {_command_of(line, leaves) for line in itertools.chain(_sent_command_lines(), _commands_in_the_source())}
    missing = set(leaves) - sent - _helper_commands()
    problems = _shrinking("GUI_GAPS", GUI_GAPS, missing - set(NO_BUTTON), "no GUI button sends")
    problems += _shrinking("NO_BUTTON", set(NO_BUTTON), missing & set(NO_BUTTON), "")
    assert not problems, "\n".join(problems)


def test_gui_runs_only_the_spindoctor_cli():
    used = {shlex.split(line)[0] for line in _sent_command_lines()} - {"spindoctor"}
    problems = _shrinking("STANDALONE_GAPS", STANDALONE_GAPS, used, "the GUI runs the standalone program")
    assert not problems, "\n".join(problems)


def test_gui_imports_no_backend_work():
    tree = ast.parse(GUI_SOURCE.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.level >= 1 or (node.module or "").startswith("spindoctor")):
            module = (node.module or "").replace("spindoctor.", "").replace("spindoctor", "")
            imported.update("{}:{}".format(module, alias.name) for alias in node.names)
    unexpected = imported - ALLOWED_IMPORTS
    problems = _shrinking("IMPORT_GAPS", IMPORT_GAPS, unexpected,
                          "gui.py imports backend code (run a CLI command instead):")
    assert not problems, "\n".join(problems)


def test_baselines_hold_no_user_names():
    """Tracebacks once put C:\\Users\\<name>\\... into the public baseline."""
    import re

    from tests.harness import real_cabinet

    paths = [Path(__file__).resolve().parent / "gui_baseline.json"]
    private = real_cabinet.baseline_path()
    if private is not None and private.is_file():
        paths.append(private)
    pattern = re.compile(r"[A-Za-z]:(?:\\\\|\\|/)+(?:Users|home)(?:\\\\|\\|/)+(?!<USER>|cabinet\b|Public\b)[^\\/\"'\s<>]+",
                         re.I)
    leaks = ["{}: {}".format(p.name, m.group(0)[:40]) for p in paths
             for m in pattern.finditer(p.read_text(encoding="utf-8"))]
    assert not leaks, "user profile paths in a baseline:\n" + "\n".join(leaks[:10])
