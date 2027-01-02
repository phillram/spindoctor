"""Which games of a PC wheel RocketLauncher can already start.

``add-pc-system`` and ``pc-rename`` find PC games by their folders under
``roms_dir``. A wheel can hold games that scan never sees: source port mods that
all start one program with their own ``Parameters``, or games set up by hand in the
wheel's shared ``Modules/PCLauncher/<System>.ini``. The PCLauncher settings tell
those from games that are gone, so a working game is never removed or replaced.
``update-db --remove-orphans`` asks the same for every game without a ROM file.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Callable, Iterable, Optional

from .rl_rom_paths import _resolve_rom_path, _RomLookup
from .rocketlauncher import _read_rl_ini, _win_safe_stem

STARTS = "starts"            # its program is there, or it is a Steam or Origin game or a web address
UNKNOWN = "unknown"          # its program is on a drive that isn't connected
GONE = "gone"                # its program isn't there any more
NOT_SET_UP = "not set up"    # PCLauncher has no program for it

# steam://..., com.epicgames.launcher://..., shell:AppsFolder\\...: an address
# Windows opens, not a file. A single letter before the colon is a drive.
_ADDRESS = re.compile(r"[a-z][a-z0-9+.-]+:", re.IGNORECASE)


class PcSetup:
    """What RocketLauncher's settings say about the games of one PC wheel."""

    def __init__(self, system: str, config, look: Optional[_RomLookup] = None):
        self.system = system
        self.roms = Path(config.roms_dir) / system if config.roms_dir else None
        self.rl_dir = Path(config.rocketlauncher_dir) if config.rocketlauncher_dir else None
        self.look = look or (_RomLookup(self.rl_dir) if self.rl_dir else None)
        self.module = self.look.modules_dir() / "PCLauncher" / "PCLauncher.ahk" if self.look else None
        self.overrides = self.look.game_overrides(system) if self.look else {}

    def _setting(self, game: str, key: str, module: Optional[Path] = None, system: str = "") -> str:
        """*key* for *game* the way PCLauncher reads it: its own INI, the wheel's, PCLauncher's.
        *module* and *system* are for a game RocketLauncher starts with another wheel's settings."""
        if self.look is None:
            return ""
        value, _ini = self.look.module_setting(
            module or self.module, system or self.system, _win_safe_stem(game), [game], key)
        return value.strip().strip('"').strip()

    def _state(self, get: Callable[[str], str]) -> str:
        # Steam or Origin starts it. RLUI writes OriginGame=false for a game that isn't one.
        if get("SteamID") or get("OriginGame").lower() not in ("", "false"):
            return STARTS
        program = get("DiscImage") or get("Application")
        if not program:
            return NOT_SET_UP
        if _ADDRESS.match(program):
            return STARTS
        path = _resolve_rom_path(program, self.rl_dir)   # relative to the RocketLauncher folder
        if path is None or not Path(path.anchor).exists():
            return UNKNOWN
        folder = _resolve_rom_path(get("WorkingFolder"), self.rl_dir)
        in_folder = _resolve_rom_path(program, folder) if folder is not None else None   # or to the game's
        return STARTS if path.exists() or (in_folder is not None and in_folder.exists()) else GONE

    def state(self, game: str) -> str:
        """STARTS, UNKNOWN, GONE or NOT_SET_UP for *game* (its database name)."""
        emulator, other_system = self.overrides.get(game.lower(), ("", ""))
        if other_system or emulator.lower() not in ("", "pclauncher"):
            return STARTS   # Games.ini starts it another way
        return self._state(lambda key: self._setting(game, key))

    def without_rom(self, game: str) -> str:
        """:meth:`state` for a game with no ROM file, on a wheel of any emulator.

        Only PCLauncher's settings name a program per game, so this is NOT_SET_UP
        unless the wheel or the game's ``Games.ini`` line uses it. ``System=`` games
        have their settings with the wheel they borrow. UNKNOWN when the wheel's
        shared INI can't be read, which looks the same as an INI without the game."""
        src = self.look.game_source(self.system, game, self.overrides)[0] if self.look else None
        module = self.look.module_file(src) if src is not None else None
        if module is None or module.name.lower() != "pclauncher.ahk":
            return NOT_SET_UP
        state = self._state(lambda key: self._setting(game, key, module, src.system))
        if state == NOT_SET_UP:
            try:
                (module.parent / f"{src.system}.ini").open("rb").close()
            except FileNotFoundError:
                pass
            except OSError:
                return UNKNOWN
        return state

    def keeps(self, game: str) -> bool:
        """True unless *game*'s program is gone or it was never set up."""
        return self.state(game) in (STARTS, UNKNOWN)

    def keeps_ini(self, ini: Path) -> bool:
        """:meth:`keeps` for a per-game INI, whatever game it is for."""
        return any(self._state(lambda key, s=section: s.get(key.lower(), "").strip('"').strip())
                   in (STARTS, UNKNOWN) for section in _read_rl_ini(ini).values())

    def only_shared(self, game: str) -> bool:
        """True for a working game with no INI of its own: writing one would take
        the place of the program set for it in the wheel's shared INI."""
        return (self.module is not None and self.keeps(game)
                and not (self.module.parent / self.system / f"{_win_safe_stem(game)}.ini").exists())

    def in_use(self, found: dict[str, Path], games: Iterable[str]) -> dict[str, str]:
        """``{title: game}`` for the *found* titles that are no new games: a working
        game of the wheel, under another name, already uses their folder."""
        games = set(games)
        if self.roms is None or all(title in games for title in found):
            return {}
        root = str(self.roms).replace("\\", "/").lower() + "/"
        used: dict[str, str] = {}
        for game in sorted(games - set(found)):
            if not self.keeps(game):
                continue
            for key in ("Application", "DiscImage", "WorkingFolder", "Parameters"):
                value = self._setting(game, key)
                if value and key != "Parameters":
                    value = str(_resolve_rom_path(value, self.rl_dir) or value)
                for part in value.replace("\\", "/").lower().split(root)[1:]:
                    used.setdefault(re.split(r'[/"|]', part, maxsplit=1)[0], game)
        out = {}
        for title, path in found.items():
            parts = str(path).replace("\\", "/").lower().split(root, 1)
            if title not in games and len(parts) == 2 and parts[1].split("/", 1)[0] in used:
                out[title] = used[parts[1].split("/", 1)[0]]
        return out

    def settings_fit(self, games: Iterable[str]) -> bool:
        """True when RocketLauncher's settings for the wheel can stay as they are: it
        finds the per-game INIs already, or some of *games* start without one."""
        src = self.look.source(self.system) if self.look else None
        if src is None or src.emulator.lower() != "pclauncher":
            return False
        finds_inis = "ini" in {e.lower().lstrip(".") for e in src.exts} and any(
            folder == self.module.parent / self.system for _text, folder in src.folders)
        return finds_inis or any(self.only_shared(game) for game in games)
