"""A synthetic HyperSpin + RocketLauncher + LEDBlinky cabinet on disk.

The layout follows a real Windows 10 cabinet: every folder SpinDoctor reads
exists, paths contain spaces, and ROMs, discs and media are small but real
files (valid zip, PNG and cue/bin), so commands run their real code paths
instead of stopping at "folder not found".
"""
from __future__ import annotations

import struct
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List
from xml.sax.saxutils import escape

SYSTEMS: Dict[str, List[str]] = {
    "MAME": ["pacman", "galaga", "dkong"],
    "Nintendo Entertainment System": ["Orbit Runner (USA)", "Pixel Rally (Europe)", "Sample Quest (Japan)"],
    "Sony PlayStation": ["Disc Hero (USA) (Disc 1)", "Disc Hero (USA) (Disc 2)", "Lone Disc (USA)"],
    "PC Games": ["Space Garden", "Tiny Racer"],
}

EMULATORS = {
    "MAME": ("MAME", "MAME", "zip"),
    "Nintendo Entertainment System": ("Nestopia", "Nestopia", "zip|nes"),
    "Sony PlayStation": ("ePSXe", "ePSXe", "cue|m3u|bin"),
    "PC Games": ("PCLauncher", "PCLauncher", "lnk|exe"),
}


def _png(width: int = 4, height: int = 4) -> bytes:
    raw = b"".join(b"\x00" + b"\xff\x00\x00\xff" * width for _ in range(height))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


@dataclass
class Cabinet:
    root: Path
    systems: Dict[str, List[str]] = field(default_factory=lambda: dict(SYSTEMS))

    @property
    def hyperspin(self) -> Path:
        return self.root / "HyperSpin"

    @property
    def rocketlauncher(self) -> Path:
        return self.root / "RocketLauncher"

    @property
    def ledblinky(self) -> Path:
        return self.root / "LEDBlinky"

    @property
    def roms(self) -> Path:
        return self.root / "ROMs"

    @property
    def emulators(self) -> Path:
        return self.root / "Emulators"

    def sample_file(self, kind: str) -> Path:
        """A real file of *kind* for file dialogs to return."""
        return {
            "png": self.hyperspin / "Media" / "MAME" / "Images" / "Wheel" / "pacman.png",
            "video": self.root / "Intros" / "Intro One.mp4",
            "xml": self.hyperspin / "Databases" / "MAME" / "MAME.xml",
            "dat": self.root / "DATs" / "MAME.dat",
            "csv": self.root / "Lists" / "games.csv",
            "exe": self.root / "PC" / "Space Garden" / "SpaceGarden.exe",
            "zip": self.roms / "MAME" / "pacman.zip",
            "keys": self.root / "Lists" / "record keys.txt",
        }[kind]


def _write(path: Path, text: str, encoding: str = "utf-8") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding=encoding)
    return path


def _database(games: List[str]) -> str:
    rows = "".join(
        '\t<game name="{0}" index="" image="">\r\n\t\t<description>{0}</description>\r\n'
        "\t\t<cloneof></cloneof>\r\n\t\t<crc></crc>\r\n\t\t<manufacturer>Example Studio</manufacturer>\r\n"
        "\t\t<year>1990</year>\r\n\t\t<genre>Action</genre>\r\n\t\t<rating>Other - NR (Not Rated)</rating>\r\n"
        "\t\t<enabled>Yes</enabled>\r\n\t</game>\r\n".format(escape(g)) for g in games
    )
    return ('<?xml version="1.0"?>\r\n<menu>\r\n\t<header>\r\n\t\t<listname>x</listname>\r\n'
            "\t\t<lastlistupdate>01/01/2026</lastlistupdate>\r\n\t</header>\r\n" + rows + "</menu>\r\n")


def build_cabinet(root: Path) -> Cabinet:
    cab = Cabinet(root=root)
    hs, rl, lb = cab.hyperspin, cab.rocketlauncher, cab.ledblinky
    png = _png()

    _write(hs / "HyperSpin.exe", "MZ stub")
    _write(hs / "Settings" / "Settings.ini",
           "[Main]\r\nMenu_Mode=multi\r\n[P1 Joystick]\r\nEnabled=false\r\n[P2 Joystick]\r\nEnabled=false\r\n"
           "[P1 Controls]\r\nUp=38\r\nDown=40\r\nStart=13\r\nExit=27\r\n[Resolution]\r\nWidth=1920\r\nHeight=1080\r\n")
    _write(hs / "Settings" / "Main Menu.ini", "[navigation]\r\nrandom_game=false\r\n")
    menu = "".join('\t<game name="{0}" />\r\n'.format(escape(s)) for s in cab.systems)
    _write(hs / "Databases" / "Main Menu" / "Main Menu.xml", '<?xml version="1.0"?>\r\n<menu>\r\n' + menu + "</menu>\r\n")
    _write(hs / "Media" / "Frontend" / "Video" / "Intro.mp4", "")
    for system, games in cab.systems.items():
        _write(hs / "Settings" / (system + ".ini"),
               "[navigation]\r\nrandom_game=false\r\nuse_last_game=false\r\n[wheel]\r\nalpha=0.15\r\n")
        _write(hs / "Databases" / system / (system + ".xml"), _database(games))
        media = hs / "Media" / system
        for sub in ("Images/Wheel", "Images/Artwork1", "Images/Backgrounds", "Video", "Themes", "Images/Genre/Wheel"):
            (media / sub).mkdir(parents=True, exist_ok=True)
        (media / "Images" / "Wheel" / (games[0] + ".png")).write_bytes(png)
        (hs / "Media" / "Main Menu" / "Images" / "Wheel").mkdir(parents=True, exist_ok=True)
        (hs / "Media" / "Main Menu" / "Images" / "Wheel" / (system + ".png")).write_bytes(png)

        rom_dir = cab.roms / system
        rom_dir.mkdir(parents=True, exist_ok=True)
        if system == "Sony PlayStation":
            for game in games:
                (rom_dir / (game + ".bin")).write_bytes(b"\x00" * 2352 * 4)
                _write(rom_dir / (game + ".cue"),
                       'FILE "{}.bin" BINARY\r\n  TRACK 01 MODE2/2352\r\n    INDEX 01 00:00:00\r\n'.format(game))
            _write(rom_dir / "Disc Hero (USA).m3u", "Disc Hero (USA) (Disc 1).cue\r\nDisc Hero (USA) (Disc 2).cue\r\n")
        elif system == "PC Games":
            for game in games:
                _write(cab.root / "PC" / game / (game.replace(" ", "") + ".exe"), "MZ stub")
        else:
            for game in games:
                with zipfile.ZipFile(rom_dir / (game + ".zip"), "w") as zf:
                    zf.writestr(game + ".bin", b"\x01\x02\x03\x04" * 16)

        emu, module, exts = EMULATORS[system]
        _write(rl / "Settings" / system / "Emulators.ini",
               "[ROM_Paths]\r\nRom_Path={}\r\nDefault_Emulator={}\r\n".format(rom_dir, emu))
        _write(rl / "Settings" / system / "Games.ini", "")
        _write(rl / "Settings" / system / "RocketLauncher.ini", "[Settings]\r\nuse_global=true\r\n")
        _write(rl / "Modules" / module / (module + ".ahk"),
               'MEmu := "{}"\r\nStartModule()\r\nRun(executable . " " . romPath . "\\\\" . romName . romExtension)\r\n'
               "7z(romPath, romName, romExtension, sevenZExtractPath)\r\nExitModule()\r\n".format(module))
        _write(cab.emulators / emu / (emu.lower() + ".exe"), "MZ stub")
    globals_ini = "".join(
        "[{0}]\r\nEmu_Path={1}\r\nRom_Extension={2}\r\nModule={3}.ahk\r\n\r\n".format(
            emu, cab.emulators / emu / (emu.lower() + ".exe"), exts, module)
        for emu, module, exts in EMULATORS.values()
    )
    _write(rl / "Settings" / "Global Emulators.ini", globals_ini)
    _write(rl / "Settings" / "Global RocketLauncher.ini", "[Settings]\r\n7z_Enabled=false\r\n[Ultimarc]\r\nServoStik_Enabled=false\r\n")
    _write(rl / "Settings" / "RocketLauncher.ini", "[Settings]\r\nFrontend_Path=..\\HyperSpin\\HyperSpin.exe\r\n")
    _write(rl / "Settings" / "Global Pause.ini", "[General Options]\r\nPause_Enabled=false\r\n")
    _write(rl / "RocketLauncher.exe", "MZ stub")
    _write(rl / "Module Extensions" / "AutoHotkey.dll", "")
    _write(rl / "Profiles" / "AHK" / "_Default.ahk", "")
    for game in cab.systems["PC Games"]:
        _write(rl / "Modules" / "PCLauncher" / "PC Games" / (game + ".ini"),
               "[{}]\r\nApplication={}\r\nWorkingFolder={}\r\n".format(
                   game, cab.root / "PC" / game / (game.replace(" ", "") + ".exe"), cab.root / "PC" / game))
    (rl / "Data" / "Statistics").mkdir(parents=True, exist_ok=True)

    _write(lb / "LEDBlinky.exe", "MZ stub")
    _write(lb / "Settings.ini", "[JDR]\r\nUseServoStik=0\r\n")
    _write(lb / "LEDBlinkyInputMap.xml", '<?xml version="1.0"?>\r\n<LEDBlinkyInputMap></LEDBlinkyInputMap>\r\n')
    _write(lb / "LEDBlinkyControlsFile.xml", '<?xml version="1.0"?>\r\n<LEDBlinkyControlsFile></LEDBlinkyControlsFile>\r\n')

    _write(cab.emulators / "MAME" / "mame.exe", "MZ stub")
    _write(cab.emulators / "MAME" / "mame.ini", "rompath  ROMs\r\n")
    _write(cab.root / "DATs" / "MAME.dat",
           '<?xml version="1.0"?>\n<datafile><header><name>MAME</name></header>'
           '<game name="pacman"><rom name="pacman.bin" size="64" crc="00000000"/></game></datafile>\n')
    _write(cab.root / "Lists" / "games.csv", "game,genre\nOrbit Runner (USA),Racing\n")
    _write(cab.root / "Lists" / "record keys.txt", "5\n1\n")
    (cab.root / "Intros").mkdir(parents=True, exist_ok=True)
    _write(cab.root / "Intros" / "Intro One.mp4", "")
    _write(cab.root / "Intros" / "Disabled" / "Intro Two.mp4", "")
    for folder in ("Output", "Backups", "AuditExports", "Temp", "Staging"):
        (cab.root / folder).mkdir(parents=True, exist_ok=True)
    return cab


def write_config(cab: Cabinet, **overrides) -> None:
    """Point SpinDoctor's config at *cab* (the caller must have re-homed HOME)."""
    from spindoctor.config import Config, save_config

    values = dict(
        roms_dir=str(cab.roms),
        hyperspin_dir=str(cab.hyperspin),
        emulators_dir=str(cab.emulators),
        rocketlauncher_dir=str(cab.rocketlauncher),
        ledblinky_dir=str(cab.ledblinky),
        mame_executable=str(cab.emulators / "MAME" / "mame.exe"),
        output_dir=str(cab.root / "Output"),
        backup_dir=str(cab.root / "Backups"),
        auto_audit_export_dir=str(cab.root / "AuditExports"),
        atomic_tmp_dir=str(cab.root / "Temp"),
        intro_randomizer_dir=str(cab.root / "Intros"),
        intro_video_target=str(cab.hyperspin / "Media" / "Frontend" / "Video" / "Intro.mp4"),
        screenscraper_devid="",
        screenscraper_devpassword="",
    )
    values.update(overrides)
    save_config(Config(**values))
