"""What each setting is for, in words: for ``config set --help``,
``config show --json``, and the list on the window's Setup page.

Every setting that ``config set`` can change has an entry here. The mappings
(``system_overrides``, ``ignore_lists``, …) have commands of their own, and the
window looks after its own settings (``gui_*``).
"""
from __future__ import annotations

import textwrap
from typing import NamedTuple, Optional

from .config import FILE_SETTINGS, PATH_SETTINGS, SECRET_SETTINGS, Config


class Setting(NamedTuple):
    key: str
    name: str
    about: str
    low: Optional[float] = None
    high: Optional[float] = None
    # The words it takes; with *free*, other words can be right too.
    choices: "tuple[str, ...]" = ()
    free: bool = False
    # SpinDoctor changes it itself, so a list to edit leaves it out.
    own: bool = False


SETTINGS: "tuple[Setting, ...]" = (
    Setting("roms_dir", "ROMs folder", "The folder with one folder for each system."),
    Setting("hyperspin_dir", "HyperSpin folder", "The folder that has Databases and Media in it."),
    Setting("emulators_dir", "Emulators folder", "The folder your emulators are in."),
    Setting("rocketlauncher_dir", "RocketLauncher folder", "Your RocketLauncher folder."),
    Setting("ledblinky_dir", "LEDBlinky folder",
            "The folder with LEDBlinky.exe and LEDBlinkyControls.xml."),
    Setting("output_dir", "Saved logs and generated files",
            "The folder for saved logs and for files SpinDoctor makes. Blank = the GUI saves no logs, and "
            "each file goes to its usual place."),
    Setting("auto_audit_export_dir", "Audit report after changes",
            "The folder where an audit report (CSV) is saved after a command changed something. Blank = off."),
    Setting("backup_dir", "Backup folder",
            "The folder for full backups, and for the copy SpinDoctor makes before it edits a file. "
            "Blank = each copy goes next to the file."),
    Setting("atomic_tmp_dir", "Temporary files folder",
            "The folder for the *.tmp file SpinDoctor writes before it replaces a file. It has to be on "
            "HyperSpin's drive: for a file on another drive it isn't used. Blank = next to the file."),
    Setting("intro_randomizer_dir", "Intro videos folder",
            "The folder with the intro videos that `introvideo swap` picks from."),
    Setting("intro_video_target", "Video HyperSpin plays at startup",
            "The full path of the file HyperSpin plays when it starts, such as "
            "<HyperSpin>/Media/Frontend/Video/Intro.mp4. `introvideo swap` replaces it."),
    Setting("screenscraper_user", "ScreenScraper user name", "Your ScreenScraper user name."),
    Setting("screenscraper_pass", "ScreenScraper password", "Your ScreenScraper password."),
    Setting("screenscraper_devid", "ScreenScraper developer ID",
            "ScreenScraper gives one on request. The bundled value, SpinDoctor, doesn't work."),
    Setting("screenscraper_devpassword", "ScreenScraper developer password",
            "The password of that developer ID."),
    Setting("thegamesdb_key", "TheGamesDB API key", "Your TheGamesDB API key."),
    Setting("default_metadata_source", "Download source",
            "Where game info and artwork come from when you don't choose. auto = ScreenScraper and TheGamesDB, "
            "or the one you have an account for. A list such as launchbox,thegamesdb is asked in that order.",
            choices=("auto", "screenscraper", "thegamesdb", "launchbox", "libretro", "arcadedb", "both"), free=True),
    Setting("region_preferences", "Region order",
            "Which copy of a game `curate` keeps first, such as USA, World, Europe, Japan."),
    Setting("backup_before_modify", "Back up files before changing them",
            "Copies a file before SpinDoctor edits it, so that you can put it back. Off = changes can't be undone."),
    Setting("match_threshold", "How alike names must be",
            "How much a found title has to look like the game's name to count as a match. 1 = exactly the same.",
            0.0, 1.0),
    Setting("interactive_matching", "Ask when a match is unsure",
            "When several titles fit, a command window asks you to choose."),
    Setting("max_concurrent_downloads", "Downloads at the same time",
            "How many files are downloaded at once.", 1, 64),
    Setting("strip_variant_tags_in_display_name", "Leave (Japan) and (Rev A) out of names",
            "On = new games are shown without such tags in HyperSpin."),
    Setting("mame_executable", "MAME program", "Your mame.exe. SpinDoctor asks it about the games it knows."),
    Setting("ffmpeg_path", "ffmpeg program",
            "The program that makes and checks videos. Blank = SpinDoctor looks for it (on PATH)."),
    Setting("demulshooter_path", "DemulShooter program",
            "Your DemulShooter.exe, for light guns. Blank = SpinDoctor looks for it."),
    Setting("demulshooter_extra_args", "Extra DemulShooter options",
            "Added to every DemulShooter command. Blank = -noresize."),
    Setting("tools_menu_dir", "Tools menu folder",
            "The folder that `install-tools --output-dir` last put its files in. SpinDoctor sets it itself.",
            own=True),
    Setting("metadata_cache_ttl_days", "Days to keep downloaded game info",
            "Until then the same question isn't sent again.", 0, 3650),
    Setting("metadata_cache_enabled", "Keep downloaded game info",
            "On = the same question isn't sent twice."),
    Setting("test_skip_systems", "Tests: wheels to leave out",
            "`test` never starts games of these wheels unless you name them."),
    Setting("test_skip_pclauncher", "Tests: leave out PC games",
            "Games that start with PCLauncher often have to be closed by hand."),
    Setting("test_skip_custom_wheels", "Tests: leave out SpinDoctor's own wheels",
            "Favorites, Recently Played, and Most Played show games of other wheels."),
    Setting("test_helper_processes", "Tests: programs that aren't the game",
            "Programs that RocketLauncher starts besides the game, added to the built-in list. !name takes one "
            "off that list."),
    Setting("test_ignore_log_errors", "Tests: harmless RocketLauncher errors",
            "Parts of error lines in RocketLauncher's log that don't count."),
    Setting("test_error_window_words", "Tests: words of an error window",
            "A pattern (regex) for window titles that mean trouble. Blank = the built-in list."),
    Setting("test_popup_grace", "Tests: seconds a message may stay",
            "How long a small window without such a word may stay before it counts as a pop-up. 0 = at once.",
            0, 120),
    Setting("test_black_rechecks", "Tests: extra looks at a black screen",
            "How often a black screen is looked at again before it counts. 0 = the first look counts.", 0, 30),
    Setting("test_black_recheck_gap", "Tests: seconds between those looks",
            "How long to wait before each extra look at a black screen.", 1, 60),
    Setting("test_game_seconds", "Tests: seconds a game runs",
            "How long a game runs before it is judged.", 1, 3600),
    Setting("test_launch_timeout", "Tests: seconds to wait for a game",
            "How long a game may take to show its window.", 5, 3600),
    Setting("test_close_timeout", "Tests: seconds to wait for it to close",
            "How long a game may take to close after the exit key.", 1, 600),
    Setting("test_cooldown", "Tests: seconds between games", "A pause after each game.", 0, 600),
    Setting("test_per_system", "Tests: games per wheel", "How many to test when you give no number.", 1, 100000),
    Setting("test_screenshot_width", "Tests: picture width", "The width of the screenshots, in pixels.", 64, 3840),
    Setting("test_results_dir", "Tests: results folder",
            "The folder for test results. Blank = the tests folder in SpinDoctor's own folder (~/.spindoctor)."),
    Setting("test_hyperspin_timeout", "Tests: seconds to wait for HyperSpin",
            "How long HyperSpin may take to show its main menu.", 10, 3600),
    Setting("test_ignore_hyperspin_log", "Tests: harmless HyperSpin lines",
            "Parts of lines in HyperSpin's log.txt that don't count."),
    Setting("test_skip_intro_video", "Tests: skip HyperSpin's intro video",
            "On = a test with HyperSpin starts without the intro."),
    Setting("test_cleanup", "Tests: files the games leave behind",
            "report = only list them, remove = copy them to the results and delete them, off = don't look.",
            choices=("report", "remove", "off")),
    Setting("test_cleanup_skip", "Tests: folders the cleanup leaves alone",
            "Folders inside the HyperSpin folder, or full paths. HyperSpin's Media and Databases are always "
            "left alone."),
    Setting("ui_scale", "Size of the GUI's text", "The GUI's View menu changes it too.", 0.6, 2.0, own=True),
    Setting("output_visible", "Show the GUI's Output panel", "The GUI's View menu changes it too.", own=True),
)
BY_KEY = {setting.key: setting for setting in SETTINGS}


def kind_of(key: str) -> str:
    """How *key* is filled in: ``on/off``, ``list``, ``number``, ``file``,
    ``folder``, ``choice``, or ``text``."""
    default = getattr(Config(), key)
    if isinstance(default, bool):
        return "on/off"
    if isinstance(default, list):
        return "list"
    if isinstance(default, (int, float)):
        return "number"
    if key in PATH_SETTINGS:
        return "file" if key in FILE_SETTINGS else "folder"
    setting = BY_KEY.get(key)       # None for one that only the window or a command of its own sets
    return "choice" if setting and setting.choices and not setting.free else "text"


def report(config: Config) -> "list[dict]":
    """Every setting in :data:`SETTINGS` with its value, for ``config show
    --json``. Of a password or key it only says whether one is set."""
    defaults = Config()
    found = []
    for setting in SETTINGS:
        default, value = getattr(defaults, setting.key), getattr(config, setting.key)
        secret = setting.key in SECRET_SETTINGS
        found.append({
            "key": setting.key, "name": setting.name, "about": setting.about, "kind": kind_of(setting.key),
            "value": ("***" if value and value != default else "") if secret else value,
            "default": "" if secret else default, "secret": secret,
            "low": setting.low, "high": setting.high, "choices": list(setting.choices), "own": setting.own,
        })
    return found


def key_help() -> str:
    """The ``Keys:`` part of ``config set --help``."""
    lines = []
    for setting in SETTINGS:
        about = f"{setting.name}. {setting.about}"
        if kind_of(setting.key) == "on/off":
            about = f"true | false: {about}"
        elif setting.choices:
            about = f"{' | '.join(setting.choices)}: {about}"
        if setting.low is not None:
            about += f" From {setting.low:g} to {setting.high:g}."
        default = getattr(Config(), setting.key)
        if default not in ("", []) and setting.key not in SECRET_SETTINGS and default != "SpinDoctor":
            shown = ",".join(default) if isinstance(default, list) else str(default).lower() \
                if isinstance(default, bool) else default
            about += f" Default: {shown}."
        wrapped = textwrap.wrap(about, 50, break_long_words=False, break_on_hyphens=False)
        first, rest = (wrapped[0], wrapped[1:]) if len(setting.key) < 25 else ("", wrapped)
        lines.append(f"  {setting.key:<25} {first}".rstrip())
        lines += [f"{'':<28}{line}" for line in rest]
    return "\n".join(lines)
