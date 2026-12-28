"""`curate` and `find-dupes` find games where RocketLauncher looks, as `audit` does.

Both used SpinDoctor's per-system extension guess on ``<roms_dir>/<System>``
only. On a real cabinet that guess knows no ``.sfc`` for "Nintendo Super
Famicom" (so the wheel looked empty), and counts the ``.bin`` tracks of a Sega
Saturn ``.cue`` as games of their own (so curate could retire a track and break
the disc). RocketLauncher's ``Rom_Path`` / ``Rom_Extension`` say what the cabinet
launches; disc tracks belong to their sheet.
"""
from __future__ import annotations

import pytest

from spindoctor.config import Config, save_config
from spindoctor.curate import apply_curation, curate_system
from spindoctor.dupes import find_duplicates_in_system

pytestmark = pytest.mark.usefixtures("isolated_config")


def _write(path, text="rom"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _cabinet(tmp_path, system, rom_ext, rom_folder=None):
    """RocketLauncher settings for *system* whose ROMs sit in *rom_folder*
    (default ``<tmp>/Games/<system>``, which is also under ``roms_dir``)."""
    rl = tmp_path / "RocketLauncher"
    roms = tmp_path / "Games"
    roms.mkdir(parents=True, exist_ok=True)
    folder = rom_folder or roms / system
    folder.mkdir(parents=True, exist_ok=True)
    _write(rl / "Settings" / system / "Emulators.ini",
           f"[ROMS]\nDefault_Emulator=Emu\nRom_Path={folder}\n\n[Emu]\nRom_Extension={rom_ext}\n")
    cfg = Config(roms_dir=str(roms), rocketlauncher_dir=str(rl), hyperspin_dir=str(tmp_path / "HyperSpin"))
    save_config(cfg)
    return cfg, folder


def _dupe_names(groups):
    return sorted(sorted(p.name for p in g.files) for g in groups)


def test_curate_finds_games_by_rocketlaunchers_extensions(tmp_path):
    cfg, folder = _cabinet(tmp_path, "Nintendo Super Famicom", "sfc|smc|zip")
    for name in ("Gradius III (Japan).sfc", "Gradius III (USA).sfc"):
        _write(folder / name)
    groups = curate_system("Nintendo Super Famicom", cfg)
    assert [(g.keep.name, [p.name for p in g.retire]) for g in groups] == [
        ("Gradius III (USA).sfc", ["Gradius III (Japan).sfc"])]


def test_curate_retires_a_disc_with_its_tracks_and_leaves_the_kept_disc_whole(tmp_path):
    cfg, folder = _cabinet(tmp_path, "Sega Saturn", "cue|ccd|chd")
    for region in ("Europe", "USA"):
        game = f"Panzer Dragoon ({region})"
        _write(folder / f"{game}.cue",
               f'FILE "{game} (Track 1).bin" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n'
               f'FILE "{game} (Track 2).bin" BINARY\n  TRACK 02 AUDIO\n    INDEX 01 00:00:00\n')
        _write(folder / f"{game} (Track 1).bin")
        _write(folder / f"{game} (Track 2).bin")
    groups = curate_system("Sega Saturn", cfg)
    assert len(groups) == 1
    assert groups[0].keep.name == "Panzer Dragoon (USA).cue"
    assert sorted(p.name for p in groups[0].retire) == [
        "Panzer Dragoon (Europe) (Track 1).bin", "Panzer Dragoon (Europe) (Track 2).bin",
        "Panzer Dragoon (Europe).cue"]
    result, manifest = apply_curation(groups, cfg, "Sega Saturn", manifest_dir=tmp_path / "manifests")
    assert len(result.archived) == 3 and manifest is not None
    assert sorted(p.name for p in folder.iterdir() if p.is_file()) == [
        "Panzer Dragoon (USA) (Track 1).bin", "Panzer Dragoon (USA) (Track 2).bin", "Panzer Dragoon (USA).cue"]


def test_curate_archives_beside_a_rom_folder_outside_roms_dir(tmp_path):
    elsewhere = tmp_path / "Other Drive" / "SFC"
    cfg, folder = _cabinet(tmp_path, "Nintendo Super Famicom", "sfc", rom_folder=elsewhere)
    for name in ("Pop'n TwinBee (Japan).sfc", "Pop'n TwinBee (Europe).sfc"):
        _write(folder / name)
    groups = curate_system("Nintendo Super Famicom", cfg)
    result, _manifest = apply_curation(groups, cfg, "Nintendo Super Famicom", manifest_dir=tmp_path / "m")
    assert [dest for _src, dest in result.archived] == [elsewhere / "_retired" / "Pop'n TwinBee (Japan).sfc"]
    assert not (tmp_path / "Games" / "Nintendo Super Famicom" / "_retired").exists()


def test_dupes_finds_formats_by_rocketlaunchers_extensions(tmp_path):
    cfg, folder = _cabinet(tmp_path, "Sharp x68000", "dim|hdm|zip")
    for name in ("Akumajou Dracula.dim", "Akumajou Dracula.zip", "Cho Ren Sha.hdm"):
        _write(folder / name)
    assert _dupe_names(find_duplicates_in_system("Sharp x68000", cfg)) == [
        ["Akumajou Dracula.dim", "Akumajou Dracula.zip"]]


def test_dupes_never_pairs_a_disc_with_its_own_tracks_or_sheet_data(tmp_path):
    cfg, folder = _cabinet(tmp_path, "Sony Playstation", "cue|bin|ccd|img|m3u|chd")
    _write(folder / "Tomba! (USA).cue", 'FILE "Tomba! (USA).bin" BINARY\n  TRACK 01 MODE2/2352\n')
    _write(folder / "Tomba! (USA).bin")
    _write(folder / "Vib-Ribbon (Japan).ccd", "[CloneCD]\n")
    _write(folder / "Vib-Ribbon (Japan).img")
    _write(folder / "Parasite Eve (USA).m3u", "Parasite Eve (USA) (Disc 1).chd\nParasite Eve (USA) (Disc 2).chd\n")
    _write(folder / "Parasite Eve (USA) (Disc 1).chd")
    _write(folder / "Parasite Eve (USA) (Disc 2).chd")
    assert find_duplicates_in_system("Sony Playstation", cfg) == []


def test_a_text_file_is_a_game_unless_a_same_named_game_file_sits_beside_it(tmp_path):
    # The cabinet's MAME wheel launches 2-player and Xbox variants from .txt files
    # (Rom_Extension=zip|7z|txt); an OpenBOR .txt beside its .pak is only a note.
    cfg, folder = _cabinet(tmp_path, "MAME", "zip|7z|txt")
    for name in ("3stooges.zip", "3stooges2play.txt", "3stooges.txt", "pacman.zip", "pacman.7z"):
        _write(folder / name)
    assert _dupe_names(find_duplicates_in_system("MAME", cfg)) == [["pacman.7z", "pacman.zip"]]


def test_without_rocketlauncher_the_extension_list_still_applies(tmp_path):
    roms = tmp_path / "Games"
    folder = roms / "Nintendo Entertainment System"
    for name in ("Contra (USA).nes", "Contra (Japan).nes", "notes.txt"):
        _write(folder / name)
    cfg = Config(roms_dir=str(roms))
    save_config(cfg)
    groups = curate_system("Nintendo Entertainment System", cfg)
    assert [(g.keep.name, [p.name for p in g.retire]) for g in groups] == [
        ("Contra (USA).nes", ["Contra (Japan).nes"])]
