"""Configuration management for SpinDoctor."""
from __future__ import annotations

import json
import re
import shutil
import sys
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import Any, Optional


CONFIG_DIR = Path.home() / ".spindoctor"
CONFIG_FILE = CONFIG_DIR / "config.json"

# Settings that are passwords or keys: never printed, logged, or shown.
SECRET_SETTINGS = ("screenscraper_pass", "screenscraper_devpassword", "thegamesdb_key")

ROM_EXTENSIONS: dict[str, list[str]] = {
    # Unknown systems fall back to this.  Broad enough to cover compressed
    # ROM dumps, CD images, and raw binary formats so that cabinets with
    # non-standard or homebrew systems get a working RL config out of the box.
    "default": [".zip", ".7z", ".rar", ".iso", ".bin", ".chd", ".cue", ".img", ".rom"],
    # Arcade / MAME
    "mame": [".zip", ".7z"],
    "arcade": [".zip", ".7z"],
    "naomi": [".zip", ".7z", ".chd"],
    "atomiswave": [".zip", ".7z", ".chd"],
    "triforce": [".zip", ".7z", ".chd"],
    # Nintendo consoles
    # Include the canonical HyperSpin database folder names (the long form
    # HyperSpin ships) alongside the short aliases — without these, folders
    # named "Nintendo Entertainment System" / "Super Nintendo Entertainment
    # System" / "Nintendo 64" fall through to the default extension list and
    # unzipped ROMs (.nes/.sfc/.z64) are missed by audit.
    "nes": [".nes", ".zip", ".7z"],
    "nintendoentertainmentsystem": [".nes", ".zip", ".7z"],
    "snes": [".sfc", ".smc", ".zip", ".7z"],
    "supernintendo": [".sfc", ".smc", ".zip", ".7z"],
    "supernintendoentertainmentsystem": [".sfc", ".smc", ".zip", ".7z"],
    "n64": [".z64", ".n64", ".v64", ".zip", ".7z"],
    "nintendo64": [".z64", ".n64", ".v64", ".zip", ".7z"],
    "gba": [".gba", ".zip", ".7z"],
    "gameboyadvance": [".gba", ".zip", ".7z"],
    "gb": [".gb", ".zip", ".7z"],
    "gameboy": [".gb", ".zip", ".7z"],
    "gbc": [".gbc", ".gb", ".zip", ".7z"],
    "gamecube": [".iso", ".gcm", ".gcz", ".wbfs", ".ciso", ".rvz", ".zip", ".7z"],
    "nintendogamecube": [".iso", ".gcm", ".gcz", ".wbfs", ".ciso", ".rvz", ".zip", ".7z"],
    "wii": [".iso", ".wbfs", ".rvz", ".gcz", ".ciso"],
    "wiiu": [".wud", ".wux", ".iso", ".rpx"],
    "nds": [".nds", ".zip", ".7z"],
    "nintendods": [".nds", ".zip", ".7z"],
    "3ds": [".3ds", ".cia", ".cci", ".zip", ".7z"],
    "nintendo3ds": [".3ds", ".cia", ".cci", ".zip", ".7z"],
    # Sega
    "genesis": [".md", ".bin", ".smd", ".zip", ".7z"],
    "megadrive": [".md", ".bin", ".smd", ".zip", ".7z"],
    "segagenesis": [".md", ".bin", ".smd", ".zip", ".7z"],
    "mastersystem": [".sms", ".bin", ".zip", ".7z"],
    "segamastersystem": [".sms", ".bin", ".zip", ".7z"],
    "gamegear": [".gg", ".bin", ".zip", ".7z"],
    "segacd": [".chd", ".cue", ".bin", ".iso"],
    "32x": [".bin", ".zip", ".7z"],
    "sega32x": [".bin", ".zip", ".7z"],
    "saturn": [".chd", ".cue", ".bin", ".iso"],
    "segasaturn": [".chd", ".cue", ".bin", ".iso"],
    "dreamcast": [".chd", ".cdi", ".gdi", ".cue"],
    "segadreamcast": [".chd", ".cdi", ".gdi", ".cue"],
    # Sony
    "psx": [".bin", ".cue", ".iso", ".img", ".chd", ".zip", ".7z"],
    "playstation": [".bin", ".cue", ".iso", ".img", ".chd", ".zip", ".7z"],
    "ps2": [".iso", ".bin", ".img", ".chd"],
    "playstation2": [".iso", ".bin", ".img", ".chd"],
    "ps3": [".iso", ".pkg"],
    "playstation3": [".iso", ".pkg"],
    "psp": [".iso", ".cso", ".pbp", ".chd"],
    "playstationportable": [".iso", ".cso", ".pbp", ".chd"],
    "ps4": [".pkg"],
    # Microsoft
    "xbox": [".iso", ".xbe", ".zip", ".7z"],
    "xbox360": [".iso"],
    # NEC / TurboGrafx
    "turbografx": [".pce", ".bin", ".zip", ".7z"],
    "turbografx16": [".pce", ".bin", ".zip", ".7z"],
    "pcengine": [".pce", ".bin", ".zip", ".7z"],
    "turbografxcd": [".chd", ".cue", ".bin", ".iso"],
    "pcenginecd": [".chd", ".cue", ".bin", ".iso"],
    # SNK
    "neogeo": [".zip", ".7z"],
    "neogeocd": [".chd", ".cue", ".iso"],
    "neogeomvs": [".zip", ".7z"],
    # Atari
    "atari2600": [".a26", ".bin", ".zip", ".7z"],
    "atari7800": [".a78", ".bin", ".zip", ".7z"],
    "atarilynx": [".lnx", ".bin", ".zip", ".7z"],
    "atarijaguar": [".j64", ".jag", ".bin", ".zip", ".7z"],
    "atarist": [".st", ".msa", ".stx", ".zip", ".7z"],
    # Commodore / Amiga
    "amiga": [".adf", ".dms", ".hdf", ".lha", ".zip", ".7z"],
    "amigacd32": [".chd", ".iso", ".cue", ".bin"],
    "c64": [".d64", ".t64", ".prg", ".crt", ".zip", ".7z"],
    "commodore64": [".d64", ".t64", ".prg", ".crt", ".zip", ".7z"],
    # 3DO
    "3do": [".iso", ".bin", ".cue", ".chd"],
    "panasonic3do": [".iso", ".bin", ".cue", ".chd"],
    # LaserDisc / Daphne-based systems
    "daphne": [".daphne", ".zip", ".7z"],
    "actionmax": [".daphne", ".zip", ".7z"],
    "americanlasergames": [".daphne", ".zip", ".7z"],
    # Other CD-based systems
    "philipscdivideo": [".chd", ".iso", ".cue", ".bin"],
    "cd-i": [".chd", ".iso", ".cue", ".bin"],
    "cdi": [".chd", ".iso", ".cue", ".bin"],
    "3dointeractivemultiplayer": [".iso", ".bin", ".cue", ".chd"],
    "pcfx": [".chd", ".cue", ".bin", ".iso"],
    # Handheld / misc
    "wonderswan": [".ws", ".wsc", ".zip", ".7z"],
    "wonderswancolor": [".wsc", ".ws", ".zip", ".7z"],
    "gameboycolor": [".gbc", ".gb", ".zip", ".7z"],
    "entexadventurevision": [".bin", ".zip", ".7z"],
    "adventurevision": [".bin", ".zip", ".7z"],
    "vectrex": [".vec", ".bin", ".zip", ".7z"],
    "colecovision": [".col", ".bin", ".rom", ".zip", ".7z"],
    "intellivision": [".int", ".bin", ".rom", ".zip", ".7z"],
    "channelf": [".chf", ".bin", ".zip", ".7z"],
    "fairchildchannelf": [".chf", ".bin", ".zip", ".7z"],
    # PC / Doujin (PCLauncher-based; extensions are .ini placeholders)
    "doujin": [".ini"],
    "doujingames": [".ini"],
}

# Ordered list — used for display, CSV columns, and download loops.
# theme is last because it's rarely downloadable via APIs.
MEDIA_TYPES = [
    "wheel",
    "background",
    "artwork",
    "title",
    "snap",
    "fade",
    "video",
    "trailer",
    "sound",
    "theme",
]

SCREENSCRAPER_API = "https://www.screenscraper.fr/api2"
THEGAMESDB_API = "https://api.thegamesdb.net/v1"


DEFAULT_LEDBLINKY_COLORS: dict[str, str] = {
    # Standard 6-button arcade panel palette (hex RGB)
    "button1": "FF0000",  # red
    "button2": "FFFF00",  # yellow
    "button3": "00FF00",  # green
    "button4": "0000FF",  # blue
    "button5": "FF00FF",  # magenta
    "button6": "00FFFF",  # cyan
    "joystick": "FFFFFF",  # white
    "start": "FFFFFF",
    "coin": "FF8000",  # orange
}


#: The settings that hold one folder or program or file.
PATH_SETTINGS = frozenset({
    "roms_dir", "hyperspin_dir", "emulators_dir", "rocketlauncher_dir", "ledblinky_dir", "output_dir",
    "auto_audit_export_dir", "intro_randomizer_dir", "intro_video_target", "mame_executable",
    "demulshooter_path", "ffmpeg_path", "backup_dir", "atomic_tmp_dir", "test_results_dir",
})
#: Those of them that may be just a program's name, which is then looked for on PATH.
_ON_PATH = frozenset({"mame_executable", "ffmpeg_path"})
#: Those that hold a file. The others hold a folder.
FILE_SETTINGS = _ON_PATH | {"intro_video_target", "demulshooter_path"}
#: Folders that are made when something is first saved in them.
_MADE_WHEN_NEEDED = frozenset({
    "output_dir", "auto_audit_export_dir", "backup_dir", "atomic_tmp_dir", "test_results_dir",
})
#: The folders a cabinet needs, for the Setup page, both wizards, and `doctor`.
#: :meth:`Config.is_valid` asks for the first two only: most commands run
#: without the others, and a drive that isn't connected shouldn't stop those.
REQUIRED_FOLDERS = ("roms_dir", "hyperspin_dir", "emulators_dir", "rocketlauncher_dir")


@dataclass
class Config:
    # Why config.json couldn't be read, when these are the defaults standing in
    # for it. Not a setting (no annotation, so no field); save_config refuses it.
    load_error = ""

    # Directories
    roms_dir: str = ""
    hyperspin_dir: str = ""
    emulators_dir: str = ""
    rocketlauncher_dir: str = ""
    ledblinky_dir: str = ""
    output_dir: str = ""
    auto_audit_export_dir: str = ""
    # Folder holding the pool of intro videos `spindoctor introvideo swap`
    # picks from (e.g. "<hyperspin_dir>\Media\Frontend\Video\Intro Video
    # Randomizer"). Videos live directly in this folder; a `Disabled\`
    # subfolder (created on demand) holds videos taken out of rotation via
    # `introvideo remove` and is never scanned as a candidate.
    intro_randomizer_dir: str = ""
    # Full path to the file HyperSpin actually plays on boot (e.g.
    # "<hyperspin_dir>\Media\Frontend\Video\Intro.mp4"). `introvideo swap`
    # overwrites this file with a randomly chosen video from
    # intro_randomizer_dir.
    intro_video_target: str = ""

    # External binaries
    mame_executable: str = ""
    demulshooter_path: str = ""           # Override DemulShooter.exe location
    demulshooter_extra_args: str = ""     # Extra CLI args appended to -target
    ffmpeg_path: str = ""                 # Override ffmpeg binary location (auto-detected from PATH when blank)

    # Metadata API credentials
    screenscraper_user: str = ""
    screenscraper_pass: str = ""
    # Per-app developer credentials sent alongside the user credentials on
    # every ScreenScraper request. ScreenScraper's api2 requires *both*
    # a per-user pair (ssid/sspassword) and a per-app pair (devid/devpassword).
    # The literal "SpinDoctor" defaults below are historical placeholders —
    # they are NOT a registered developer account and ScreenScraper rejects
    # every request that ships them with HTTP 403. ScreenScraper issues a
    # developer pair on request through its forum (scraper.
    # SCREENSCRAPER_DEVELOPER_REQUEST_URL); a member account from the sign-up
    # page is only the user login. Set the values via the Setup tab
    # (ScreenScraper devid / devpassword) or
    # `spindoctor config set screenscraper_devid <value>`.
    screenscraper_devid: str = "SpinDoctor"
    screenscraper_devpassword: str = "SpinDoctor"
    thegamesdb_key: str = ""
    # auto: ScreenScraper first with TheGamesDB filling gaps when both are
    # configured, else whichever is.  Also screenscraper | thegamesdb | both.
    default_metadata_source: str = "auto"

    # Behavior
    backup_before_modify: bool = True
    # Root folder for all automatic backups. When set, auto-backups (e.g. the
    # .bak written before an in-place XML save) go to a named subfolder here
    # instead of next to the source file. Full library backups default to this
    # folder when no explicit --target is given.
    backup_dir: str = ""
    # Scratch folder for the *.tmp files written during atomic XML/JSON saves.
    # When blank (the default), each temp file lands next to the real file
    # (target.parent) — which is safe but scatters *.tmp files through the
    # HyperSpin tree.  Set this to a dedicated folder (e.g. D:\SpinDoctorTemp)
    # to keep temp files in one place that is easy to inspect and clean.
    # MUST be on the same filesystem/drive as your HyperSpin directory;
    # SpinDoctor silently falls back to target.parent for any write whose
    # target is on a different drive.
    atomic_tmp_dir: str = ""
    max_concurrent_downloads: int = 4
    match_threshold: float = 0.80
    interactive_matching: bool = True
    strip_variant_tags_in_display_name: bool = False

    # Caching
    metadata_cache_ttl_days: int = 30
    metadata_cache_enabled: bool = True

    # GUI preferences
    # ui_scale multiplies the named-font sizes (TkDefaultFont, etc.) and
    # the initial window geometry, so cabinet owners on 1280x720 (or
    # ultra-HD) can fit the whole tab on screen. Clamped to [0.6, 2.0].
    ui_scale: float = 1.0
    # Hides the bottom Output panel when False. Persisted so the
    # preference survives restarts.
    output_visible: bool = True
    # Persisted Tk geometry string (e.g. "1280x800+120+60") and last
    # active page name. Restored on the next launch so a
    # cabinet owner who lives in the Curate or Wheels tab doesn't have
    # to re-navigate every time. Empty string = "use the calculated
    # default geometry".
    gui_window_geometry: str = ""
    # DPI scale (physical / 96-DPI pixels) the geometry above was saved at,
    # so the window keeps its physical size if the display scale changes.
    # Configs saved before SpinDoctor was DPI-aware hold 96-DPI sizes,
    # which is what the 1.0 default means.
    gui_window_dpi_scale: float = 1.0
    gui_window_maximized: bool = False
    # The last page by name ("" = open the default page).
    gui_last_active_page: str = ""
    # The folder `install-tools --output-dir` put Tools-menu helpers in, so
    # `uninstall-tools` finds them. Empty: none there, or the default folder.
    tools_menu_dir: str = ""
    # User-chosen ScreenScraper region preferences for the Curate tab.
    # Restored on next launch; empty list falls back to top-level
    # region_preferences. Action mode (archive/delete) is NOT persisted.
    gui_curate_regions: list[str] = field(default_factory=list)
    # Files `curate` leaves alone, by system: unticked in the GUI's preview of
    # duplicates. Names only, so a move of the ROM folder changes nothing.
    curate_keep_files: dict[str, list[str]] = field(default_factory=dict)
    # Last picked subset of systems for the Metadata & Media tab's
    # multi-system fetch-meta selector. Restored on next launch.
    gui_meta_subset: list[str] = field(default_factory=list)
    # Fetch-meta preference (non-destructive — the Apply checkbox is not here).
    gui_meta_auto_best: bool = True

    # LEDBlinky default per-button color palette (hex RGB strings)
    ledblinky_default_colors: dict[str, str] = field(
        default_factory=lambda: dict(DEFAULT_LEDBLINKY_COLORS)
    )

    # Region/version preference order used by `spindoctor curate` to choose
    # the canonical ROM per game. First match wins. Override per-run with
    # `--regions USA,Japan` on the CLI.
    region_preferences: list[str] = field(
        default_factory=lambda: ["USA", "World", "Europe", "Japan"]
    )

    # Per-system ignore lists  {system_name: [rom_name, ...], "_global": [...]}
    ignore_lists: dict[str, list[str]] = field(default_factory=dict)

    # User-supplied overrides for hardcoded system lookups.  Lets users add
    # support for new consoles (e.g. a future PS7) or PC/Windows/Steam game
    # libraries without editing source.
    # Schema:
    #   {
    #     "Sony Playstation 7": {
    #         "screenscraper_id": 999,        # int
    #         "thegamesdb_id": 99,             # int
    #         "rom_extensions": [".ps7"],      # list[str]
    #         "layout": "per-game-folder",     # "per-game-folder" | "multi-disc-m3u" | "flat"
    #         "emulator": "RPCS7",             # free-form
    #         "recursive_scan": True,          # walk subdirectories under <roms_dir>/<system>/
    #         "title_strategy": "smart",       # "smart" | "stem" | "parent_folder"
    #         "lightgun": True,                # System uses Sinden / DemulShooter
    #         "launchbox_platform": "Sony PSP",  # str or list[str], searched in order
    #         "libretro_system": "Sony_-_PlayStation_Portable",  # str or list[str]
    #     }
    #   }
    system_overrides: dict[str, dict] = field(default_factory=dict)

    # Per-(system, game) overrides that force a specific ScreenScraper /
    # TheGamesDB game ID instead of relying on fuzzy name matching. Useful
    # when a title's ROM-set name doesn't match well against the scraper's
    # own title (language barrier, alternate punctuation, a remaster's
    # subtitle, etc.) — find the right game on the scraper's own site,
    # copy its ID, and set it here once. Every future fetch-meta /
    # fetch-media run for that exact game uses the override automatically,
    # bypassing search entirely (match_score is forced to 1.0).
    # Schema:
    #   {
    #     "Nintendo DS": {
    #         "Golden Sun - Dark Dawn (USA)": {
    #             "screenscraper_id": 5775,   # int — from screenscraper.fr/gameinfos.php?gameid=5775
    #             "thegamesdb_id": 11251,     # int — from thegamesdb.net/game.php?id=11251
    #         }
    #     }
    #   }
    game_overrides: dict[str, dict[str, dict]] = field(default_factory=dict)

    # Per-emulator window-title fragments used as PCLauncher's FadeTitle= key.
    # Merged with (and takes precedence over) the built-in EMULATOR_WINDOW_TITLES
    # table in rocketlauncher.py.  Add entries here for any emulator whose games
    # in Favorites / Recently Played / Most Played produce the error:
    #   "There was an error waiting for the window ahk_pid XXXX"
    # The value is matched as a case-insensitive substring of the emulator's
    # window title.  The key must match the emulator name exactly as it appears
    # in RocketLauncherUI (i.e. the Default_Emulator= value in Settings/<System>/Emulators.ini).
    # Example:
    #   {
    #     "Supermodel": "Supermodel",
    #     "Model 2": "Sega Model 2",
    #     "Teknoparrot": "Teknoparrot"
    #   }
    emulator_window_titles: dict[str, str] = field(default_factory=dict)

    # `spindoctor test` (launch-testing games through RocketLauncher).
    # Wheels never launched unless named with --system or --include-skipped.
    test_skip_systems: list[str] = field(default_factory=list)
    # PCLauncher games often need a manual exit, so they are skipped too.
    test_skip_pclauncher: bool = True
    # SpinDoctor's Favorites / Recently Played / Most Played copy other wheels' games.
    test_skip_custom_wheels: bool = True
    # Programs RocketLauncher starts that aren't the game, added to the
    # built-in list (AutoHotkey, 7z, DTLite, keymappers…); "!name" removes one.
    test_helper_processes: list[str] = field(default_factory=list)
    # Substrings of harmless RocketLauncher log ERROR lines.
    test_ignore_log_errors: list[str] = field(default_factory=lambda: ["No CRC defined"])
    # Regex for pop-up titles that mean trouble; blank = the built-in list.
    test_error_window_words: str = ""
    # Seconds a dialog box with no such word may stay (a game's start box its
    # starter answers) before it counts as a pop-up; 0 = at once.
    test_popup_grace: int = 5
    # A screen that looks black when the game is judged is looked at this many
    # more times, this many seconds apart, before it counts as black (a game
    # between two scenes is dark for a moment); 0 rechecks = judge the first look.
    test_black_rechecks: int = 3
    test_black_recheck_gap: int = 2
    test_game_seconds: int = 20      # how long a game runs before it is judged
    test_launch_timeout: int = 90    # how long to wait for a game window
    test_close_timeout: int = 25     # how long to wait after the exit key
    test_cooldown: int = 3           # pause between games
    test_per_system: int = 3         # games per wheel when no count is given
    test_screenshot_width: int = 480
    # Where run folders go; blank = ~/.spindoctor/tests.
    test_results_dir: str = ""
    # --with-hyperspin: seconds to wait for HyperSpin's Main Menu, harmless
    # log.txt lines (substrings), and whether to skip the intro video.
    test_hyperspin_timeout: int = 180
    test_ignore_hyperspin_log: list[str] = field(default_factory=list)
    test_skip_intro_video: bool = True
    # Files the games create during a test run: "report" (list them),
    # "remove" (back up, then delete) or "off".
    test_cleanup: str = "report"
    # Folders the cleanup leaves alone, relative to hyperspin_dir (or absolute):
    # RocketLauncher's 7-Zip cache and the statistics the run restores itself.
    # HyperSpin's Media and Databases are left alone whatever this says.
    test_cleanup_skip: list[str] = field(
        default_factory=lambda: ["cache", "RocketLauncher\\Data\\Statistics"])

    # ── derived paths ──────────────────────────────────────────────────────────

    @property
    def databases_dir(self) -> Path:
        return Path(self.hyperspin_dir) / "Databases"

    @property
    def media_dir(self) -> Path:
        return Path(self.hyperspin_dir) / "Media"

    @property
    def effective_atomic_tmp_dir(self) -> Optional[Path]:
        """Return the configured atomic temp dir, or None if unset.

        Callers pass this to db.save() / save_store() as the ``tmp_dir``
        argument.  The write helpers perform the same-filesystem check and
        silently fall back to target.parent if the configured path is on a
        different drive — so the property just hands back the raw Path (or
        None) without doing its own validation.
        """
        return Path(self.atomic_tmp_dir) if self.atomic_tmp_dir else None

    # ── validation ─────────────────────────────────────────────────────────────

    def is_valid(self) -> tuple[bool, list[str]]:
        if self.load_error:
            return False, [self.load_error]
        errors = [f"{key} {problem}" for key in REQUIRED_FOLDERS[:2] if (problem := self._unusable(key))]
        return len(errors) == 0, errors

    def _unusable(self, key: str) -> str:
        """Why the folder or file *key* names can't be used, as words that follow its name."""
        value = getattr(self, key) or ""
        if not value:
            return "is not set" if key in REQUIRED_FOLDERS else ""
        if key in _ON_PATH and value == PureWindowsPath(value).name:
            return "" if shutil.which(value) else f"is not a program on PATH: {value}"
        path = Path(value)
        try:
            if path.exists():
                if key in FILE_SETTINGS:
                    return f"is a folder, not a file: {value}" if path.is_dir() else ""
                return "" if path.is_dir() else f"is a file, not a folder: {value}"
            # HyperSpin needs no intro video, and `introvideo swap` makes the file.
            if key in _MADE_WHEN_NEEDED or (key == "intro_video_target" and path.parent.is_dir()):
                return ""
        except OSError as exc:
            return (f"can't be opened: {value} ({exc.strerror or exc}). "
                    "If it needs a login, open it in File Explorer first.")
        return f"does not exist: {value}"

    def path_problem(self, key: str) -> str:
        """What looks wrong with the folder or file *key* names, as words that
        follow its name; "" when nothing does. Worth a warning, not a reason to
        stop: a drive may just not be connected. Waits for a drive that is slow."""
        problem = self._unusable(key)
        if key == "hyperspin_dir" and not problem:
            with suppress(OSError):
                if not self.databases_dir.is_dir():
                    return f"has no Databases folder, so it may not be your HyperSpin folder: {self.hyperspin_dir}"
        return problem

    def path_problems(self) -> dict[str, str]:
        """``{setting: what looks wrong with it}`` for every folder and file setting."""
        found = {key: self.path_problem(key) for key in self.__dataclass_fields__ if key in PATH_SETTINGS}
        return {key: problem for key, problem in found.items() if problem}

    # ── typed values ───────────────────────────────────────────────────────────

    @staticmethod
    def clean_value(key: str, typed: str) -> str:
        """What to save for a *typed* text setting.

        A path loses the quotes Windows' "Copy as path" puts around it. Raises
        ``ValueError`` for one that isn't a full path: which folder it means
        would depend on where SpinDoctor is started.
        """
        value = typed.strip()
        if key not in PATH_SETTINGS:
            return value
        value = value.strip('"').strip()
        if len(value) > 1 and value[0] == value[-1] == "'":
            value = value[1:-1].strip()
        if key in _ON_PATH and value == PureWindowsPath(value).name:
            return value
        if value and not (Path(value).is_absolute() or PureWindowsPath(value).is_absolute()):
            raise ValueError(f"{value} isn't a full path. Type all of it, such as D:\\Games.")
        return value

    @classmethod
    def clean_folder(cls, key: str, typed: str) -> str:
        """:meth:`clean_value` for a folder that has to be there: raises
        ``ValueError`` as well when it is blank or can't be found."""
        value = cls.clean_value(key, typed)
        if not value:
            raise ValueError("this can't be blank.")
        try:
            found = Path(value).is_dir()
        except OSError as exc:
            raise ValueError(f"{value} can't be opened ({exc.strerror or exc}).") from exc
        if not found:
            raise ValueError(f"there is no folder {value}.")
        return value

    # ── ignore list helpers ────────────────────────────────────────────────────

    def is_ignored(self, rom_name: str, system_name: str) -> bool:
        # Windows, RocketLauncher and HyperSpin don't tell capitals apart.
        name = rom_name.casefold()
        return any(name == ignored.casefold()
                   for key in ("_global", system_name) for ignored in self.ignore_lists.get(key, []))

    def ignored_names(self, system_name: str) -> set[str]:
        """The names :meth:`is_ignored` says yes to, lower-cased, for a caller
        with a whole wheel to check."""
        return {name.casefold() for key in ("_global", system_name) for name in self.ignore_lists.get(key, [])}

    def add_ignore(self, rom_name: str, system_name: str) -> None:
        if system_name not in self.ignore_lists:
            self.ignore_lists[system_name] = []
        if rom_name not in self.ignore_lists[system_name]:
            self.ignore_lists[system_name].append(rom_name)

    def remove_ignore(self, rom_name: str, system_name: str) -> bool:
        lst = self.ignore_lists.get(system_name, [])
        kept = [name for name in lst if name.casefold() != rom_name.casefold()]
        removed = len(kept) < len(lst)
        lst[:] = kept
        return removed

    # ── lightgun helpers ───────────────────────────────────────────────────────

    def lightgun_systems(self) -> list[str]:
        """System names with ``lightgun: true`` in their override map."""
        return sorted(
            name for name, ovr in (self.system_overrides or {}).items()
            if isinstance(ovr, dict) and ovr.get("lightgun")
        )

    def set_lightgun(self, system_name: str, enabled: bool) -> None:
        ovr = self.system_overrides.setdefault(system_name, {})
        if enabled:
            ovr["lightgun"] = True
        else:
            ovr.pop("lightgun", None)
            if not ovr:
                self.system_overrides.pop(system_name, None)

    # ── serialization ──────────────────────────────────────────────────────────

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Config":
        known = set(cls.__dataclass_fields__)
        values = {k: v for k, v in data.items() if k in known}
        return cls(**values)


_OVERRIDE_CACHE: Optional[dict[str, dict]] = None


def get_system_overrides() -> dict[str, dict]:
    """Return the user-supplied system overrides map (cached)."""
    global _OVERRIDE_CACHE
    if _OVERRIDE_CACHE is None:
        _OVERRIDE_CACHE = load_config().system_overrides or {}
    return _OVERRIDE_CACHE


_GAME_OVERRIDE_CACHE: Optional[dict[str, dict[str, dict]]] = None


def get_game_overrides() -> dict[str, dict[str, dict]]:
    """Return the user-supplied per-(system, game) ID overrides map (cached)."""
    global _GAME_OVERRIDE_CACHE
    if _GAME_OVERRIDE_CACHE is None:
        _GAME_OVERRIDE_CACHE = load_config().game_overrides or {}
    return _GAME_OVERRIDE_CACHE


def get_game_override(system_name: str, game_name: str) -> dict:
    """Return the override dict for one (system, game) pair, or {}."""
    return get_game_overrides().get(system_name, {}).get(game_name, {})


def reset_override_cache() -> None:
    """Drop the in-memory override caches so the next lookup re-reads disk."""
    global _OVERRIDE_CACHE, _GAME_OVERRIDE_CACHE
    _OVERRIDE_CACHE = None
    _GAME_OVERRIDE_CACHE = None


class ConfigUnreadableError(OSError):
    """``config.json`` holds settings that can't be read, so it isn't written over."""


def parse_json(raw: bytes) -> Any:
    """Raises ``ValueError`` saying where *raw* goes wrong."""
    try:
        return json.loads(raw.decode("utf-8-sig"))  # some editors save with a BOM
    except UnicodeDecodeError as exc:
        line = raw.count(b"\n", 0, exc.start) + 1
        raise ValueError(f"line {line}: it isn't saved as UTF-8 text") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"line {exc.lineno}, column {exc.colno}: {exc.msg}") from exc


def _parse_config(raw: bytes) -> Config:
    """Raises ``ValueError`` saying where *raw* goes wrong."""
    data = parse_json(raw)
    if not isinstance(data, dict):
        raise ValueError("the settings aren't inside one pair of { }")
    return Config.from_dict(data)


def config_problem() -> str:
    """What is wrong with ``config.json`` and where; "" when it is fine or not there."""
    if not CONFIG_FILE.exists():
        return ""
    with open(CONFIG_FILE, "rb") as f:
        raw = f.read()
    try:
        _parse_config(raw)
    except ValueError as exc:
        return str(exc)
    return ""


def _describe_problem(problem: str) -> str:
    # The place comes before the long path: doctor cuts a line at the window's edge.
    return (f"{CONFIG_FILE.name} is unreadable ({problem}). Fix {CONFIG_FILE} in a text editor, "
            "or delete it to start again with default settings.")


def refuse_unreadable_config() -> None:
    """Raise :class:`ConfigUnreadableError` when ``config.json`` can't be written without losing settings."""
    try:
        problem = config_problem()
    except OSError:
        return  # in use or not allowed: the save says so, if it still is
    if problem:
        raise ConfigUnreadableError(_describe_problem(problem))


def keep_unreadable_copy(path: Path, raw: bytes) -> str:
    """Copy the unreadable file once per version of it; returns a note saying where."""
    from ._utils import unique_path

    try:
        for copy in path.parent.glob(f"{path.stem}.corrupt-*.json"):
            if copy.read_bytes() == raw:
                return f" A copy is in {copy}."
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = unique_path(path.with_suffix(f".corrupt-{stamp}.json"))
        shutil.copy2(path, backup)
        backup.touch()  # self-doctor --fix deletes by age, which starts now
    except OSError:
        return ""
    return f" Backed up to {backup}."


def load_config() -> Config:
    """The saved settings, or the defaults when there is no ``config.json``.

    The defaults also stand in for a file that can't be read, so that commands
    can still say what is wrong; ``load_error`` marks those, and
    :func:`save_config` won't write them over the file.
    """
    if not CONFIG_FILE.exists():
        return Config()
    with open(CONFIG_FILE, "rb") as f:
        raw = f.read()
    try:
        return _parse_config(raw)
    except ValueError as exc:
        config = Config()
        config.load_error = _describe_problem(str(exc))
        print(
            f"spindoctor: warning — using default settings: {config.load_error}{keep_unreadable_copy(CONFIG_FILE, raw)}",
            file=sys.stderr,
        )
        return config


def _unknown_settings() -> dict:
    """What ``config.json`` holds that isn't a setting here: added by hand, or by another version."""
    if not CONFIG_FILE.exists():
        return {}
    return {k: v for k, v in parse_json(CONFIG_FILE.read_bytes()).items() if k not in Config.__dataclass_fields__}


def save_config(config: Config) -> None:
    """Write *config* to ``config.json``, and keep what the file holds besides.

    Raises :class:`ConfigUnreadableError` when the file holds something that
    can't be read, or when *config* stands in for such a file: its settings
    would be lost.
    """
    from ._utils import atomic_write_bytes
    from ._errors import humanize_oserror
    refuse_unreadable_config()
    if config.load_error:
        raise ConfigUnreadableError(config.load_error)
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        settings = {**config.to_dict(), **_unknown_settings()}
        atomic_write_bytes(CONFIG_FILE, json.dumps(settings, indent=2).encode("utf-8"))
    except OSError as exc:
        raise OSError(humanize_oserror(exc, action="save config.json")) from exc
    reset_override_cache()


def rom_extensions_of(text: str) -> list[str]:
    """The file types in *text*, as ``.ext``, however they are written:
    ``zip,7z``, ``.iso; .bin``, ``*.zip *.7z``, or RocketLauncher's ``zip|7z``."""
    types = (part.lstrip("*.") for part in re.split(r"[\s,;|]+", text))
    return list(dict.fromkeys(f".{t}" for t in types if t))


def get_rom_extensions(system_name: str) -> list[str]:
    """SpinDoctor's ROM extension list for a system folder named *system_name*.

    RocketLauncher's own ``Rom_Extension`` for the system says what the cabinet
    launches and wins where it is set (see :func:`spindoctor.audit.find_system_roms`);
    this is the fallback. Order: the user's ``system_overrides`` entry, then
    SpinDoctor's table (exact or contained name), then the ES-DE list
    (``_rom_extensions_esde``) for systems SpinDoctor's table doesn't name,
    then an abbreviation of one of SpinDoctor's keys, then the broad default.
    """
    # User override wins
    ovr = get_system_overrides().get(system_name, {})
    if isinstance(ovr.get("rom_extensions"), list):
        saved = rom_extensions_of(",".join(str(e) for e in ovr["rom_extensions"]))
        if saved:
            return saved

    from ._rom_extensions_esde import ESDE_ROM_EXTENSIONS

    key = system_name.lower().replace(" ", "")
    # Exact match first
    if key in ROM_EXTENSIONS:
        return ROM_EXTENSIONS[key]
    # A known key contained *in* the folder name (e.g. "Sega Genesis" →
    # "segagenesis" → key "genesis"): the LONGEST such key is the most
    # specific, so "nes" never wins over "genesis".
    contained = [k for k in ROM_EXTENSIONS if k != "default" and k in key]
    if contained:
        return ROM_EXTENSIONS[max(contained, key=lambda k: (len(k), k))]
    # Systems SpinDoctor's table doesn't name: ES-DE's list, the same way.
    alnum = re.sub(r"[^a-z0-9]", "", key)
    if alnum in ESDE_ROM_EXTENSIONS:
        return ESDE_ROM_EXTENSIONS[alnum]
    # Whole words only ("Super Famicom" in "Nintendo Super Famicom"), so
    # "Handheld Electronic" never reads as ES-DE's "electron".
    words = [w for w in re.split(r"[^a-z0-9]+", system_name.lower()) if w]
    runs = {"".join(words[i:j]) for i in range(len(words)) for j in range(i + 1, len(words) + 1)}
    contained = [k for k in ESDE_ROM_EXTENSIONS if k in runs]
    if contained:
        return ESDE_ROM_EXTENSIONS[max(contained, key=lambda k: (len(k), k))]
    # Otherwise the folder name may be an abbreviation contained in a key
    # (e.g. "ST" → "atarist"): pick the SHORTEST matching key so a 2-char
    # abbreviation isn't swallowed by an unrelated long key that merely
    # happens to contain those letters ("st" inside "...syStem").
    abbrev = [k for k in ROM_EXTENSIONS if k != "default" and key in k]
    if abbrev:
        return ROM_EXTENSIONS[min(abbrev, key=lambda k: (len(k), k))]
    return ROM_EXTENSIONS["default"]


def get_systems(config: Config) -> list[str]:
    # Use a case-insensitive dict so that a ROMs folder named "PC GAMES" and a
    # Databases folder named "PC Games" collapse to one entry.  The databases_dir
    # name takes priority because HyperSpin drives its system names from there.
    canonical: dict[str, str] = {}
    # Guard on the configured dir being non-empty: Path("") is Path(".") and
    # Path("")/"Databases" is a CWD-relative "Databases", so without these guards
    # an unconfigured Config would scan whatever folders happen to sit in the
    # process's current working directory.
    if config.roms_dir:
        roms_path = Path(config.roms_dir)
        if roms_path.exists():
            for p in roms_path.iterdir():
                if p.is_dir():
                    canonical[p.name.lower()] = p.name
    if config.hyperspin_dir:
        db_path = Path(config.databases_dir)
        if db_path.exists():
            for p in db_path.iterdir():
                if p.is_dir():
                    canonical[p.name.lower()] = p.name  # databases_dir wins on collision
    return sorted(canonical.values())
