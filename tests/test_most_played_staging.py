"""``stats-report build-wheel --output-dir`` stages the real wheel, and only there.

Staging swapped ``hyperspin_dir`` for the staging folder before building, so
every game's source database (and media, and every wheel without a ROM
folder) was looked for there: each game was skipped as "not found in source
HyperSpin database" and the staged Most Played wheel came out empty.  The
sources are now read from the live HyperSpin folder and only the writes go
to the staging folder.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from spindoctor.config import Config, save_config
from spindoctor.database import HyperspinDatabase
from spindoctor.medialink import LinkMode


def _write(path, data=b""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
    return path


def _cabinet(tmp_path):
    """Two played games: Tetris on a wheel with a ROM folder, Doom on a PC
    wheel that has none (only its database names it)."""
    hs, rl, roms = tmp_path / "hs", tmp_path / "rl", tmp_path / "roms"
    _write(hs / "Databases" / "Super Nintendo" / "Super Nintendo.xml",
           '<menu><game name="Tetris"><description>Tetris</description>'
           '<year>1992</year><genre>Puzzle</genre></game></menu>')
    _write(hs / "Databases" / "PC Games" / "PC Games.xml",
           '<menu><game name="Doom"><description>Doom</description>'
           '<genre>Shooter</genre></game></menu>')
    _write(hs / "Databases" / "Main Menu" / "Main Menu.xml",
           '<menu>\n  <game name="Super Nintendo" />\n  <game name="PC Games" />\n</menu>\n')
    _write(hs / "Media" / "Super Nintendo" / "Images" / "Wheel" / "Tetris.png", b"tetris wheel")
    _write(hs / "Media" / "PC Games" / "Video" / "Doom.mp4", b"doom video")
    _write(roms / "Super Nintendo" / "Tetris.sfc", b"rom")
    _write(rl / "Data" / "Statistics" / "Super Nintendo.ini",
           "[Tetris]\nNumber_of_Times_Played=3\nTotal_Time_Played=600\n"
           "Last_Time_Played=2026-04-27 18:33:12\n")
    _write(rl / "Data" / "Statistics" / "PC Games.ini",
           "[Doom]\nNumber_of_Times_Played=1\nTotal_Time_Played=300\n"
           "Last_Time_Played=2026-04-28 20:00:00\n")
    return Config(roms_dir=str(roms), hyperspin_dir=str(hs), rocketlauncher_dir=str(rl))


def _snapshot(*roots):
    return {p: p.read_bytes() for root in roots for p in sorted(root.rglob("*")) if p.is_file()}


def _stage(tmp_path, *extra):
    from spindoctor.cli import cli

    stage = tmp_path / "stage"
    result = CliRunner().invoke(
        cli, ["stats-report", "build-wheel", "--output-dir", str(stage),
              "--media-mode", "copy", "--apply", *extra],
    )
    assert result.exit_code == 0, result.output
    return stage, result.output


def test_staged_wheel_has_the_played_games(config_home, tmp_path):
    save_config(_cabinet(tmp_path))
    stage, output = _stage(tmp_path)
    assert "not found in source HyperSpin database" not in output
    db = HyperspinDatabase("Most Played", stage / "Databases" / "Most Played" / "Most Played.xml")
    db.load()
    games ={g.name: g for g in db.iter_xml_order()}
    assert list(games) == ["Tetris", "Doom"]          # most played first
    assert games["Tetris"].description == "01. Tetris (Super Nintendo)"
    assert games["Tetris"].genre == "Puzzle" and games["Tetris"].year == "1992"
    assert games["Doom"].description == "02. Doom (PC Games)"
    assert (stage / "Databases" / "Most Played" / ".spindoctor-synthetic").exists()


def test_staging_copies_the_games_media_into_the_staging_folder(config_home, tmp_path):
    save_config(_cabinet(tmp_path))
    stage, _ = _stage(tmp_path)
    media = stage / "Media" / "Most Played"
    assert (media / "Images" / "Wheel" / "Tetris.png").read_bytes() == b"tetris wheel"
    assert (media / "Video" / "Doom.mp4").read_bytes() == b"doom video"


def test_staging_writes_nothing_in_the_live_folders(config_home, tmp_path):
    save_config(_cabinet(tmp_path))
    hs, rl = tmp_path / "hs", tmp_path / "rl"
    before = _snapshot(hs, rl)
    _stage(tmp_path)
    assert _snapshot(hs, rl) == before


def test_staged_main_menu_is_the_live_menu_with_the_wheel_added(config_home, tmp_path):
    save_config(_cabinet(tmp_path))
    stage, _ = _stage(tmp_path)
    menu = HyperspinDatabase("Main Menu", stage / "Databases" / "Main Menu" / "Main Menu.xml",
                             enabled_as_attribute=True)
    menu.load()
    assert [g.name for g in menu.iter_xml_order()] == ["Super Nintendo", "PC Games", "Most Played"]


def test_no_main_menu_is_staged_when_the_live_one_lists_the_wheel(config_home, tmp_path):
    cfg = _cabinet(tmp_path)
    _write(cfg.databases_dir / "Main Menu" / "Main Menu.xml",
           '<menu>\n  <game name="Super Nintendo" />\n  <game name="Most Played" />\n</menu>\n')
    save_config(cfg)
    stage, _ = _stage(tmp_path)
    assert not (stage / "Databases" / "Main Menu").exists()


def test_settings_and_bundled_art_are_staged_only_where_live_lacks_them(config_home, tmp_path):
    cfg = _cabinet(tmp_path)
    hs = Path(cfg.hyperspin_dir)
    _write(hs / "Settings" / "Most Played.ini", "[exe info]\nhyperlaunch=true\n; own\n")
    _write(hs / "Media" / "Main Menu" / "Images" / "Wheel" / "Most Played.png", b"own wheel art")
    save_config(cfg)
    stage, output = _stage(tmp_path)
    # The live wheel's own files would be replaced by copying the staged folder in.
    assert not (stage / "Settings" / "Most Played.ini").exists()
    assert not (stage / "Media" / "Main Menu" / "Images" / "Wheel" / "Most Played.png").exists()
    # What the live wheel lacks is staged, as a live build would install it.
    assert (stage / "Media" / "Main Menu" / "Images" / "Backgrounds" / "Most Played.png").is_file()
    assert (stage / "Media" / "Most Played" / "Sound" / "Wheel Click.mp3").is_file()
    assert "skipped (already exists)" in output


def test_settings_ini_is_staged_when_live_has_none(config_home, tmp_path):
    save_config(_cabinet(tmp_path))
    stage, _ = _stage(tmp_path)
    assert "hyperlaunch=true" in (stage / "Settings" / "Most Played.ini").read_text(encoding="utf-8")
    assert not (tmp_path / "hs" / "Settings" / "Most Played.ini").exists()


def test_library_staging_never_writes_launchers(config_home, tmp_path):
    from spindoctor.playtime import build_most_played_wheel

    cfg = _cabinet(tmp_path)
    stage = tmp_path / "stage"
    summary = build_most_played_wheel(cfg, media_mode=LinkMode.COPY, output_dir=stage)
    assert summary.entries == 2
    assert summary.inis_written == 0
    assert summary.db_path == stage / "Databases" / "Most Played" / "Most Played.xml"
    assert not (tmp_path / "rl" / "Modules").exists()
    assert not (tmp_path / "rl" / "Settings").exists()


@pytest.mark.parametrize("staged", [False, True])
def test_live_build_unchanged(config_home, tmp_path, staged):
    """Without --output-dir the wheel is still built in place, launchers and all."""
    from spindoctor.playtime import build_most_played_wheel

    cfg = _cabinet(tmp_path)
    if staged:
        build_most_played_wheel(cfg, media_mode=LinkMode.COPY, output_dir=tmp_path / "stage")
    summary = build_most_played_wheel(cfg, media_mode=LinkMode.COPY)
    assert summary.entries == 2
    assert summary.db_path == cfg.databases_dir / "Most Played" / "Most Played.xml"
    assert (cfg.media_dir / "Most Played" / "Images" / "Wheel" / "Tetris.png").exists()
    assert (tmp_path / "rl" / "Settings" / "Most Played.ini").exists()
    assert (tmp_path / "hs" / "Settings" / "Most Played.ini").exists()


@pytest.mark.parametrize("command", ["stats-report", "spindoctor-stats"])
def test_preview_lists_the_games_apply_puts_on_the_wheel(config_home, tmp_path, capsys, command):
    cfg = _cabinet(tmp_path)
    save_config(cfg)
    stats = tmp_path / "rl" / "Data" / "Statistics"
    game = "Number_of_Times_Played=9\nTotal_Time_Played=9000\nLast_Time_Played=2026-04-29 20:00:00\n"
    _write(stats / "Gone Wheel.ini", "[Zelda]\n" + game)
    _write(stats / "Super Nintendo.ini",
           (stats / "Super Nintendo.ini").read_text(encoding="utf-8") + "[Not In The List]\n" + game)

    def run(*args):
        if command == "stats-report":
            from spindoctor.cli import cli
            result = CliRunner().invoke(cli, ["stats-report", "build-wheel", "--media-mode", "none", *args])
            assert result.exit_code == 0, result.output
            return result.output
        from spindoctor.playtime import main
        assert main(["build-wheel", "--media-mode", "none", *args]) == 0
        return capsys.readouterr().out

    preview = run("--limit", "2")
    run("--limit", "2", "--apply")

    db = HyperspinDatabase("Most Played", tmp_path / "hs/Databases/Most Played/Most Played.xml")
    db.load()
    on_wheel = [g.name for g in db.iter_xml_order()]
    assert on_wheel == ["Tetris"]
    listing = preview[preview.index("would build"):]
    assert "1 entries" in listing and "Tetris" in listing
    assert not [name for name in ("Zelda", "Not In The List", "Doom") if name in listing]
