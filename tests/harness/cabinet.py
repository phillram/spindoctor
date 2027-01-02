"""A synthetic HyperSpin + RocketLauncher + LEDBlinky cabinet on disk.

The layout follows a real Windows 10 cabinet: every folder SpinDoctor reads
exists, paths contain spaces, and ROMs, discs and media are small but real
files (valid zip, PNG and cue/bin), so commands run their real code paths
instead of stopping at "folder not found".
"""
from __future__ import annotations

import json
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
    integrated: bool = False

    @property
    def hyperspin(self) -> Path:
        return self.root if self.integrated else self.root / "HyperSpin"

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
            "video2": self.root / "Intros" / "Disabled" / "Intro Two.mp4",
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


def build_cabinet(root: Path, *, integrated: bool = False) -> Cabinet:
    """Build invented data, optionally with HyperSpin at the cabinet root.

    The integrated profile models nested tools, mixed INI layouts, shared
    ROM routing and two RGB controllers. It never reads a user's cabinet.
    """
    cab = Cabinet(root=root, integrated=integrated)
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
               "[ROMS]\r\nRom_Path={}\r\nDefault_Emulator={}\r\n".format(rom_dir, emu))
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
    # Play statistics in the shape RocketLauncher writes them (invented
    # values): without any, stats-report and its exports never ran past
    # "no statistics", which hid a crash that a real cabinet hit.
    _write(rl / "Data" / "Statistics" / "Nintendo Entertainment System.ini",
           "[General]\r\nSystem_Total_Played_Time=5400\r\n"
           "[TopTen_Time_Played]\r\n1_Name=Orbit Runner (USA)\r\n1_Description=Orbit Runner (USA)\r\n"
           "1_Time_Played=5400\r\n"
           "[TopTen_Times_Played]\r\n1_Name=Orbit Runner (USA)\r\n1_Description=Orbit Runner (USA)\r\n"
           "1_Times_Played=4\r\n"
           "[Top_Ten_Average_Time_Played]\r\n1_Name=Orbit Runner (USA)\r\n1_Description=Orbit Runner (USA)\r\n"
           "1_Average_Time_Played=1350\r\n"
           "[Orbit Runner (USA)]\r\nNumber_of_Times_Played=3\r\nLast_Time_Played=Friday June 12, 2026 08:18:02 PM\r\n"
           "Average_Time_Played=1350\r\nTotal_Time_Played=5400\r\n")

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
    _generated_batch(cab)
    if integrated:
        _integrated_settings(cab)
    return cab


def _generated_batch(cab: Cabinet) -> None:
    """A batch of Generate Media that waits to be put in: one drawn title."""
    system, game = "Nintendo Entertainment System", "Pixel Rally (Europe)"
    folder = cab.root / "Output" / "generated-media" / "2026-01-01_120000 wheel pictures"
    file = "Media/{}/Images/Wheel/{}.png".format(system, game)
    (folder / file).parent.mkdir(parents=True)
    (folder / file).write_bytes(_png())
    _write(folder / "stage.json", json.dumps({
        "what": "wheel pictures", "made": "2026-01-01T12:00:00", "put_in": "",
        "items": [{"system": system, "game": game, "title": game, "media": "wheel", "kind": "drawn", "file": file,
                   "note": ""}]}))


def _integrated_settings(cab: Cabinet) -> None:
    """Structural patterns only; no imported paths, identities or licences."""
    rl, hs, lb = cab.rocketlauncher, cab.hyperspin, cab.ledblinky
    _write(rl / "Settings" / "RocketLauncher.ini",
           "[Settings]\nFrontend_Path=..\\HyperSpin.exe\n")
    # A second wheel shares MAME's folder but must only audit its own games.
    cab.systems["Arcade Classics"] = ["pacman"]
    _write(hs / "Databases" / "Arcade Classics" / "Arcade Classics.xml", _database(["pacman"]))
    for system in ("MAME", "Arcade Classics"):
        _write(rl / "Settings" / system / "Emulators.ini",
               "[Roms]\nDefault_Emulator=MAME\nRom_Path=..\\ROMs\\MAME\n")
    # Versioned emulator aliases are configuration, not hard-coded program names.
    _write(rl / "Settings" / "Nintendo Entertainment System" / "Emulators.ini",
           "[ROMS]\nDefault_Emulator=Console Emulator 9.9\nRom_Path=..\\ROMs\\Nintendo Entertainment System\n"
           "[Console Emulator 9.9]\nRom_Extension=zip|nes\n")
    _write(cab.emulators / "Console Emulator 9.9" / "console.exe", "MZ stub")
    global_ini = rl / "Settings" / "Global Emulators.ini"
    _write(global_ini, global_ini.read_text(encoding="utf-8").replace("Rom_Extension=lnk|exe", "Rom_Extension=ini") +
           "\n[Console Emulator 9.9]\nEmu_Path=..\\Emulators\\Console Emulator 9.9\\console.exe\n"
           "Rom_Extension=zip|nes\nModule=Nestopia.ahk\n")
    # Both forms coexist on installed cabinets; folder routing takes priority.
    pc_path = "Modules\\PCLauncher\\PC Games"
    _write(rl / "Settings" / "PC Games" / "Emulators.ini",
           f"[ROMS]\nDefault_Emulator=PCLauncher\nRom_Path={pc_path}\n"
           "[PCLauncher]\nRom_Extension=ini\n")
    _write(rl / "Settings" / "PC Games.ini",
           f"[Settings]\nDefault_Emulator=PCLauncher\nRom_Path={pc_path}\n"
           "[PCLauncher]\nRom_Extension=ini\n")
    _write(hs / "Databases" / "Main Menu" / "Main Menu.xml",
           "<menu>" + "".join(f'<game name="{escape(s)}" />' for s in cab.systems) + "</menu>")
    # Real LEDBlinky uses dat/emulator/controlGroup, not an empty invented root.
    _write(lb / "Color-RGB.ini",
           "[Colors]\nBlack=0,0,0\nWhite=48,48,48\nRed=48,0,0\nGreen=0,48,0\nBlue=0,0,48\nYellow=48,48,0\n")
    _write(lb / "Controls.ini",
           "[pacman]\nnumPlayers=2\nalternating=1\nP1_JOYSTICK=1\nP1_START=1\nP1_COIN=1\n"
           "[galaga]\nnumPlayers=2\nalternating=1\nP1_BUTTON1=1\nP1_START=1\nP1_COIN=1\n")
    _write(lb / "Colors.ini",
           "[pacman]\nP1_JOYSTICK=Yellow\nP1_START=White\nP1_COIN=White\n"
           "[galaga]\nP1_BUTTON1=Red\nP1_START=White\nP1_COIN=White\n")
    groups = (
        '<controlGroup groupName="DEFAULT" numPlayers="2" alternating="0">'
        '<player number="0"><control name="UI_CANCEL" alwaysActive="1" color="Red" inputCodes="KEYCODE_ESC" />'
        '<control name="UI_SELECT" alwaysActive="1" color="Green" inputCodes="KEYCODE_ENTER" /></player>'
        '<player number="1"><control name="P1_BUTTON1" color="White" inputCodes="KEYCODE_A" /></player>'
        '</controlGroup>'
    )
    _write(lb / "LEDBlinkyControls.xml", '<?xml version="1.0"?><dat>' +
           "".join(f'<emulator emuname="{name}">{groups}</emulator>'
                   for name in ("MAME", "Nintendo_Entertainment_System", "PC_Games")) +
           '<controlDefaults><control name="UI_CANCEL" inputCodes="|KEYCODE_ESC" '
           'allowConfigPlayerNum="0" /></controlDefaults></dat>')
    controllers = []
    for number, codes in ((1, ("KEYCODE_ESC", "KEYCODE_ENTER")), (2, ("KEYCODE_A", "KEYCODE_B"))):
        ports = "".join(
            f'<port number="{i * 3 + channel + 1}" type="{rgb}" label="Button {i + 1}" inputCodes="{code}" />'
            for i, code in enumerate(codes) for channel, rgb in enumerate("RGB")
        )
        controllers.append(f'<ledController name="RGB controller" type="6" id="{number}">{ports}</ledController>')
    _write(lb / "LEDBlinkyInputMap.xml", '<?xml version="1.0"?><dat>' + "".join(controllers) + "</dat>")


def write_config(cab: Cabinet, **overrides) -> None:
    """Point SpinDoctor's config at *cab* (the caller must have re-homed HOME)."""
    from spindoctor.config import save_config

    save_config(config_for(cab, **overrides))


def config_for(cab: Cabinet, **overrides):
    """The config that points at *cab*, without saving it."""
    from spindoctor.config import Config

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
    return Config(**values)
