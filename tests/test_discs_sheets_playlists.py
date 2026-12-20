"""`check-discs` reads disc sheets and wheel lists; `update-db` leaves out
discs an `.m3u` already plays.

On a real cabinet five of 147 Sega CD `.cue` sheets named a `.bin` that
wasn't there or gave it without quotes, two listed tracks past the end of a
cut-short `.bin`, and a Dreamcast `.gdi` named a track file its set lacked:
emulators then fail or play without music, and chdman stops on the sheet.
Wheels also listed each disc of a game as its own entry, and a plain
`update-db --apply` put back the later discs that an `.m3u` already plays.
Each test builds a small HyperSpin + RocketLauncher tree in a temp dir.
"""
from __future__ import annotations

from click import unstyle
from click.testing import CliRunner

from spindoctor.audit import RomPathIndex
from spindoctor.cli import cli
from spindoctor.config import Config, save_config
from spindoctor.database import HyperspinDatabase
from spindoctor import discs

SECTOR = 2352


def _write(path, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _cabinet(tmp_path, system, games=(), rom_ext="m3u|chd|cue|gdi", folder=None):
    """HyperSpin + RocketLauncher dirs for one wheel whose Rom_Path is *folder*
    (default ``<tmp>/Games/<system>``); returns (config, ROM folder)."""
    hs = tmp_path / "HyperSpin"
    rl = tmp_path / "RocketLauncher"
    roms = tmp_path / "Games"
    folder = folder or roms / system
    folder.mkdir(parents=True, exist_ok=True)
    xml = "".join(f'<game name="{g}"/>' for g in games)
    _write(hs / "Databases" / system / f"{system}.xml", f"<menu>{xml}</menu>")
    _write(rl / "Settings" / system / "Emulators.ini",
           f"[ROMS]\nDefault_Emulator=DuckStation\nRom_Path={folder}\n"
           f"[DuckStation]\nRom_Extension={rom_ext}\n")
    cfg = Config(roms_dir=str(roms), hyperspin_dir=str(hs), rocketlauncher_dir=str(rl))
    save_config(cfg)
    return cfg, folder


def _issues(report, kind):
    return [i for i in report.issues if i.kind == kind]


# ─── .cue sheets ─────────────────────────────────────────────────────────────


def test_cue_naming_a_missing_file_fails_and_names_the_renamed_one(tmp_path, config_home):
    cfg, folder = _cabinet(tmp_path, "Panasonic 3DO")
    _write(folder / "Return Fire (USA).cue",
           'FILE "ReturnFire.bin" BINARY\n  TRACK 01 MODE1/2048\n    INDEX 01 00:00:00\n')
    (folder / "Return Fire (USA).bin").write_bytes(b"\0" * 2048)
    (folder / "Other Game (USA).bin").write_bytes(b"\0" * 2048)

    report = discs.check_discs("Panasonic 3DO", cfg)

    [issue] = report.issues
    assert (issue.kind, issue.level) == ("sheet-missing-file", "fail")
    assert issue.location.name == "Return Fire (USA).cue"
    assert '"ReturnFire.bin" is not there' in issue.detail
    assert '"Return Fire (USA).bin" is' in issue.detail
    assert report.sheets_checked == 1


def test_cue_track_files_present_in_another_case_or_unquoted_only_warn(tmp_path, config_home):
    cfg, folder = _cabinet(tmp_path, "Sega CD")
    _write(folder / "Crime Patrol (USA).cue",
           "FILE Crime Patrol (USA) (Track 1).bin BINARY\n"
           "  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n"
           'FILE "crime patrol (usa) (track 2).bin" BINARY\n'
           "  TRACK 02 AUDIO\n    INDEX 00 00:00:00\n    INDEX 01 00:02:00\n")
    (folder / "Crime Patrol (USA) (Track 1).bin").write_bytes(b"\0" * SECTOR * 10)
    (folder / "Crime Patrol (USA) (Track 2).bin").write_bytes(b"\0" * SECTOR * 200)

    report = discs.check_discs("Sega CD", cfg)

    assert {(i.kind, i.level) for i in report.issues} == {
        ("sheet-unquoted-name", "warn"), ("sheet-name-case", "warn")}
    [unquoted] = _issues(report, "sheet-unquoted-name")
    assert 'take only "Crime"' in unquoted.detail
    [case] = _issues(report, "sheet-name-case")
    assert '"Crime Patrol (USA) (Track 2).bin" on disk' in case.detail


def test_cue_tracks_past_the_end_of_a_cut_short_bin_warn(tmp_path, config_home):
    cfg, folder = _cabinet(tmp_path, "Sega CD")
    sheet = ('FILE "Dungeon (USA).bin" BINARY\n'
             "  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n"
             "  TRACK 02 AUDIO\n    INDEX 00 00:02:00\n    INDEX 01 00:04:00\n"
             "  TRACK 03 AUDIO\n    INDEX 01 00:06:00\n")
    _write(folder / "Dungeon (USA).cue", sheet)
    # Track 2 starts at 300 sectors, track 3 at 450: a 250-sector file holds neither.
    (folder / "Dungeon (USA).bin").write_bytes(b"\0" * SECTOR * 250)

    report = discs.check_discs("Sega CD", cfg)

    [issue] = report.issues
    assert (issue.kind, issue.level) == ("sheet-track-past-end", "warn")
    assert issue.detail.startswith('track 2, 3 start(s) past the end of "Dungeon (USA).bin"')

    (folder / "Dungeon (USA).bin").write_bytes(b"\0" * SECTOR * 500)
    assert discs.check_discs("Sega CD", cfg).issues == []


def test_track_start_counts_each_tracks_own_sector_size(tmp_path, config_home):
    """A 2048-byte data track followed by 2352-byte audio in one file."""
    cfg, folder = _cabinet(tmp_path, "Sega CD")
    _write(folder / "Mixed (USA).cue",
           'FILE "Mixed (USA).bin" BINARY\n'
           "  TRACK 01 MODE1/2048\n    INDEX 01 00:00:00\n"
           "  TRACK 02 AUDIO\n    INDEX 01 00:04:00\n")
    # Track 2 starts at 300 * 2048 bytes: inside a file of 300 * 2048 + 100 sectors of audio.
    (folder / "Mixed (USA).bin").write_bytes(b"\0" * (300 * 2048 + 100 * SECTOR))

    assert discs.check_discs("Sega CD", cfg).issues == []


def test_cue_without_a_file_line_fails(tmp_path, config_home):
    cfg, folder = _cabinet(tmp_path, "Sega CD")
    _write(folder / "Empty (USA).cue", "REM nothing here\n")

    [issue] = discs.check_discs("Sega CD", cfg).issues

    assert (issue.kind, issue.level) == ("sheet-unreadable", "fail")


# ─── .gdi sheets ─────────────────────────────────────────────────────────────


def test_gdi_with_a_missing_track_file_and_wrong_count_fails(tmp_path, config_home):
    cfg, folder = _cabinet(tmp_path, "Sega Dreamcast")
    game = folder / "Sword (USA)"
    _write(game / "Sword (USA).gdi",
           "4\n1 0 4 2352 track01.bin 0\n2 756 0 2352 track02.raw 0\n"
           "3 45000 4 2352 track03.bin 0\n")
    for name in ("track01.bin", "track03.bin"):
        (game / name).write_bytes(b"\0" * SECTOR)

    report = discs.check_discs("Sega Dreamcast", cfg)

    assert sorted((i.kind, i.level) for i in report.issues) == [
        ("sheet-missing-file", "fail"), ("sheet-track-count", "fail")]
    assert '"track02.raw" is not there' in _issues(report, "sheet-missing-file")[0].detail
    assert "says 4 track(s), but it lists 3" in _issues(report, "sheet-track-count")[0].detail


def test_gdi_with_quoted_names_and_every_track_is_clean(tmp_path, config_home):
    cfg, folder = _cabinet(tmp_path, "Sega Dreamcast")
    _write(folder / "Good (USA).gdi",
           '3\n1 0 4 2352 "Good (USA) (Track 1).bin" 0\n'
           '2 756 0 2352 "Good (USA) (Track 2).raw" 0\n'
           '3 45000 4 2352 "Good (USA) (Track 3).bin" 0\n')
    for n, ext in ((1, "bin"), (2, "raw"), (3, "bin")):
        (folder / f"Good (USA) (Track {n}).{ext}").write_bytes(b"\0" * SECTOR)

    report = discs.check_discs("Sega Dreamcast", cfg)

    assert report.issues == []
    assert report.sheets_checked == 1


def test_a_playlist_in_the_windows_code_page_is_read(tmp_path, config_home):
    cfg, folder = _cabinet(tmp_path, "Sony Playstation")
    (folder / "Poké (Disc 1).chd").write_bytes(b"chd")
    (folder / "Poké (Disc 1).m3u").write_bytes(b"Pok\xe9 (Disc 1).chd\r\nPok\xe9 (Disc 2).chd\r\n")

    [issue] = discs.check_discs("Sony Playstation", cfg).issues

    assert issue.kind == "playlist-references-missing"
    assert "Poké (Disc 2).chd" in issue.detail


# ─── wheels that list each disc as its own game ─────────────────────────────


def test_disc_part_reads_disc_disk_and_side_tags():
    assert discs.disc_part("Game (USA) (Disc 2)").base == "Game (USA)"
    tosec = discs.disc_part("Game (1987)(Publisher)(Disk 1 of 2)(Side B)")
    assert (tosec.base, tosec.label, tosec.number, tosec.side) == (
        "Game (1987)(Publisher)", "Disk 1 of 2 Side B", 1, "B")
    boot = discs.disc_part("Adventure (USA) (Disk 3 (Boot))")
    assert (boot.base, boot.number) == ("Adventure (USA)", 3)
    assert discs.disc_part("Metal Gear (USA) (Disc 1) (Subsistence)").base == "Metal Gear (USA) (Subsistence)"
    assert discs.disc_part("Twin (Japan) (Disk Writer)") is None
    assert discs.disc_part("Magazine (Germany) (Magic Disk 12)") is None
    assert discs.disc_part("Side Pocket (USA)") is None


def test_games_listed_once_per_disc_are_reported_per_wheel(tmp_path, config_home):
    games = ["Alone (USA) (Disc 2)", "Alone (USA) (Disc 1)",
             "Baker Street (USA) (Disk 1 Side A)", "Baker Street (USA) (Disk 1 Side B)",
             "Solo (USA) (Disc 1)", "Twin (Japan) (Disk Writer)", "Plain (USA)"]
    cfg, folder = _cabinet(tmp_path, "Sony Playstation", games)
    _write(folder / "Alone (USA) (Disc 1).m3u", "Alone (USA) (Disc 1).chd\nAlone (USA) (Disc 2).chd\n")
    for n in (1, 2):
        (folder / f"Alone (USA) (Disc {n}).chd").write_bytes(b"chd")

    report = discs.check_discs("Sony Playstation", cfg)

    assert report.issues == []
    assert [(g.base, g.entries, g.parts, g.playlist) for g in report.per_disc] == [
        ("Alone (USA)", ["Alone (USA) (Disc 1)", "Alone (USA) (Disc 2)"],
         ["Disc 1", "Disc 2"], "Alone (USA) (Disc 1).m3u"),
        ("Baker Street (USA)", ["Baker Street (USA) (Disk 1 Side A)",
                                "Baker Street (USA) (Disk 1 Side B)"],
         ["Disk 1 Side A", "Disk 1 Side B"], ""),
    ]
    # m3u is in the wheel's Rom_Extension, so the hint says the emulator takes playlists.
    assert "DuckStation starts .m3u playlists on this wheel" in report.one_entry_hint


def test_hint_without_m3u_offers_a_playlist_or_the_boot_disc(tmp_path, config_home):
    cfg, _folder = _cabinet(tmp_path, "Sega Saturn",
                            ["Atlantis (Europe) (Disc 1)", "Atlantis (Europe) (Disc 2)"],
                            rom_ext="cue")

    report = discs.check_discs("Sega Saturn", cfg)

    assert [g.base for g in report.per_disc] == ["Atlantis (Europe)"]
    assert "put m3u first in its Rom_Extension" in report.one_entry_hint
    assert "keep the boot disc's entry" in report.one_entry_hint


def test_sheets_are_read_from_the_wheels_rom_path(tmp_path, config_home):
    """Rom_Path is <tmp>/Discs/roms, not <roms_dir>/<System>."""
    cfg, folder = _cabinet(tmp_path, "Sega CD", folder=tmp_path / "Discs" / "roms")
    _write(folder / "Lost (USA).cue", 'FILE "Lost (USA).bin" BINARY\n  TRACK 01 MODE1/2352\n')

    report = discs.check_discs("Sega CD", cfg, rom_index=RomPathIndex(cfg))

    assert [i.kind for i in report.issues] == ["sheet-missing-file"]


def test_check_discs_command_prints_levels_and_the_per_disc_list(tmp_path, config_home):
    cfg, folder = _cabinet(tmp_path, "Sega CD",
                           ["Night (USA) (Disc 1)", "Night (USA) (Disc 2)"], rom_ext="chd|cue")
    _write(folder / "Broken (USA).cue", 'FILE "Gone (USA).bin" BINARY\n  TRACK 01 MODE1/2352\n')

    result = CliRunner().invoke(cli, ["check-discs", "--system", "Sega CD"])

    assert result.exit_code == 0, result.output
    out = " ".join(unstyle(result.output).split())
    assert "FAIL sheet-missing-file" in out
    assert 'FILE "Gone (USA).bin" is not there' in out
    assert "INFO 1 game(s) listed once per disc, disk or side (2 entries):" in out
    assert "Night (USA): Disc 1, Disc 2" in out
    assert "1 disc issue(s), 1 game(s) listed once per disc total." in out


# ─── update-db and .m3u playlists ───────────────────────────────────────────


def _db_names(cfg, system):
    return set(HyperspinDatabase(system, cfg.databases_dir / system / f"{system}.xml").games())


def _update_db(system, *args):
    return CliRunner().invoke(cli, ["update-db", "--system", system, *args])


def test_update_db_leaves_out_later_discs_a_playlist_plays(tmp_path, config_home):
    cfg, folder = _cabinet(tmp_path, "Sony Playstation", ["Alone (USA) (Disc 1)"])
    _write(folder / "Alone (USA) (Disc 1).m3u", "Alone (USA) (Disc 1).chd\nAlone (USA) (Disc 2).chd\n")
    for name in ("Alone (USA) (Disc 1).chd", "Alone (USA) (Disc 2).chd", "Other (USA).chd"):
        (folder / name).write_bytes(b"chd")

    dry = _update_db("Sony Playstation")
    assert dry.exit_code == 0, dry.output
    out = unstyle(dry.output)
    assert "Left out 1 disc file(s) an .m3u already plays" in out
    assert "Alone (USA) (Disc 2) in Alone (USA) (Disc 1).m3u" in out
    assert "+ Other (USA)" in out and "+ Alone (USA) (Disc 2)" not in out

    result = _update_db("Sony Playstation", "--apply")
    assert result.exit_code == 0, result.output
    assert _db_names(cfg, "Sony Playstation") == {"Alone (USA) (Disc 1)", "Other (USA)"}


def test_update_db_game_adds_a_playlist_disc_when_named(tmp_path, config_home):
    cfg, folder = _cabinet(tmp_path, "Sony Playstation", ["Alone (USA) (Disc 1)"])
    _write(folder / "Alone (USA) (Disc 1).m3u", "Alone (USA) (Disc 1).chd\nAlone (USA) (Disc 2).chd\n")
    for n in (1, 2):
        (folder / f"Alone (USA) (Disc {n}).chd").write_bytes(b"chd")

    result = _update_db("Sony Playstation", "--game", "Alone (USA) (Disc 2)", "--apply")

    assert result.exit_code == 0, result.output
    assert "Alone (USA) (Disc 2)" in _db_names(cfg, "Sony Playstation")


def test_a_playlist_the_module_writes_keeps_the_first_disc(tmp_path, config_home):
    """Sega CD: m3u isn't in Rom_Extension; the module writes Game.m3u at each
    start, and the wheel starts Disc 1.  A new game gets its Disc 1 only."""
    cfg, folder = _cabinet(tmp_path, "Sega CD", [], rom_ext="chd|cue")
    _write(folder / "Night (USA).m3u", "Night (USA) (Disc 2).chd\nNight (USA) (Disc 1).chd\n")
    for n in (1, 2):
        (folder / f"Night (USA) (Disc {n}).chd").write_bytes(b"chd")

    result = _update_db("Sega CD", "--apply")

    assert result.exit_code == 0, result.output
    assert _db_names(cfg, "Sega CD") == {"Night (USA) (Disc 1)"}


def test_a_playlist_the_wheel_starts_itself_is_the_only_entry(tmp_path, config_home):
    cfg, folder = _cabinet(tmp_path, "Sony Playstation", [])
    _write(folder / "Night (USA).m3u", "Night (USA) (Disc 1).chd\nNight (USA) (Disc 2).chd\n")
    for n in (1, 2):
        (folder / f"Night (USA) (Disc {n}).chd").write_bytes(b"chd")

    result = _update_db("Sony Playstation", "--apply")

    assert result.exit_code == 0, result.output
    assert _db_names(cfg, "Sony Playstation") == {"Night (USA)"}


def test_split_playlist_discs_reads_playlists_in_a_game_folder_layout(tmp_path):
    """<folder>\\<game>\\<game>.chd, listed by an .m3u one folder up."""

    class Entry:
        def __init__(self, name, path):
            self.rom_name, self.rom_path = name, path

    disc2 = tmp_path / "Game (Disc 2)" / "Game (Disc 2).chd"
    disc2.parent.mkdir()
    disc2.write_bytes(b"chd")
    (tmp_path / "Game (Disc 1).chd").write_bytes(b"chd")
    _write(tmp_path / "Game (Disc 1).m3u", "Game (Disc 1).chd\nGame (Disc 2)\\Game (Disc 2).chd\n")
    entry = Entry("Game (Disc 2)", disc2)

    keep, skipped = discs.split_playlist_discs([entry])

    assert keep == []
    assert [(e.rom_name, p.name) for e, p in skipped] == [("Game (Disc 2)", "Game (Disc 1).m3u")]
