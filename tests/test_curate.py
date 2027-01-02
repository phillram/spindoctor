"""Region/version curation: pick the canonical ROM and archive/undo the rest."""
from __future__ import annotations

import json
import re
import sys
from unittest.mock import Mock

import pytest
from click.testing import CliRunner
from rich.console import Console

import spindoctor.cli as cli_mod
import spindoctor.curate as curate_mod
from spindoctor.cli import cli
from spindoctor.config import Config, load_config, save_config
from spindoctor.curate import (
    apply_curation, curate_system, find_latest_manifest, undo_curation,
)


@pytest.fixture
def isolated_config(config_home, monkeypatch):
    monkeypatch.setattr(curate_mod, "CURATION_DIR", config_home / "curation")


def _cfg(roms_dir):
    cfg = Config()
    cfg.roms_dir = str(roms_dir)
    save_config(cfg)
    return cfg


def _make(roms, system, *names):
    sys_dir = roms / system
    sys_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for name in names:
        p = sys_dir / name
        p.write_text("rom-bytes", encoding="utf-8")
        paths.append(p)
    return paths


def test_region_priority_usa_beats_japan(isolated_config, tmp_path):
    roms = tmp_path / "roms"
    _make(roms, "nes",
          "Mario (USA).nes",
          "Mario (Japan).nes",
          "Mario (Europe).nes")
    cfg = _cfg(roms)

    groups = curate_system("nes", cfg, preferences=["USA", "World", "Europe", "Japan"])
    assert len(groups) == 1
    g = groups[0]
    assert g.keep.name == "Mario (USA).nes"
    retire_names = sorted(p.name for p in g.retire)
    assert retire_names == ["Mario (Europe).nes", "Mario (Japan).nes"]


def test_region_preference_can_invert(isolated_config, tmp_path):
    roms = tmp_path / "roms"
    _make(roms, "nes",
          "Mario (USA).nes",
          "Mario (Japan).nes")
    cfg = _cfg(roms)

    groups = curate_system("nes", cfg, preferences=["Japan", "USA"])
    assert groups[0].keep.name == "Mario (Japan).nes"


def test_revision_latest_beats_earlier(isolated_config, tmp_path):
    roms = tmp_path / "roms"
    _make(roms, "nes",
          "Zelda (USA) (Rev 1).nes",
          "Zelda (USA) (Rev 2).nes",
          "Zelda (USA).nes")
    cfg = _cfg(roms)

    groups = curate_system("nes", cfg, preferences=["USA"])
    assert len(groups) == 1
    assert groups[0].keep.name == "Zelda (USA) (Rev 2).nes"


def test_revision_oldest_when_inverted(isolated_config, tmp_path):
    roms = tmp_path / "roms"
    _make(roms, "nes",
          "Zelda (USA) (Rev 1).nes",
          "Zelda (USA) (Rev 2).nes")
    cfg = _cfg(roms)

    groups = curate_system(
        "nes", cfg, preferences=["USA"], prefer_revision_latest=False,
    )
    assert groups[0].keep.name == "Zelda (USA) (Rev 1).nes"


def test_prototype_excluded_by_default(isolated_config, tmp_path):
    roms = tmp_path / "roms"
    _make(roms, "nes",
          "Earthbound (USA).nes",
          "Earthbound (Proto).nes")
    cfg = _cfg(roms)

    groups = curate_system("nes", cfg, preferences=["USA"])
    assert len(groups) == 1
    g = groups[0]
    assert g.keep.name == "Earthbound (USA).nes"
    assert [p.name for p in g.retire] == ["Earthbound (Proto).nes"]
    assert "prototype" in g.reasons["Earthbound (Proto).nes"].lower()


def test_prototype_included_when_flag_off(isolated_config, tmp_path):
    """If only a proto exists for a title, it shouldn't get filtered to nothing."""
    roms = tmp_path / "roms"
    _make(roms, "nes",
          "OnlyProto (Proto).nes",
          "OnlyProto (Beta).nes")
    cfg = _cfg(roms)

    groups = curate_system(
        "nes", cfg, preferences=["USA"], prefer_no_proto=False,
    )
    assert len(groups) == 1
    # With flag off, both are eligible; tiebreak picks lexicographically.
    assert groups[0].keep.name in {"OnlyProto (Beta).nes", "OnlyProto (Proto).nes"}


def test_proto_fallback_when_only_protos_exist(isolated_config, tmp_path):
    """prefer_no_proto on, but every variant is a proto: still return a group."""
    roms = tmp_path / "roms"
    _make(roms, "nes",
          "Mystery (Proto).nes",
          "Mystery (Beta).nes")
    cfg = _cfg(roms)

    groups = curate_system("nes", cfg, preferences=["USA"])
    assert len(groups) == 1


def test_single_variant_titles_dropped(isolated_config, tmp_path):
    roms = tmp_path / "roms"
    _make(roms, "nes", "Solo (USA).nes")
    cfg = _cfg(roms)

    assert curate_system("nes", cfg, preferences=["USA"]) == []


def test_archive_move_then_undo_round_trip(isolated_config, tmp_path):
    roms = tmp_path / "roms"
    _make(roms, "nes",
          "Mario (USA).nes",
          "Mario (Japan).nes")
    cfg = _cfg(roms)

    groups = curate_system("nes", cfg, preferences=["USA", "Japan"])
    result, manifest = apply_curation(groups, cfg, "nes", action="archive")

    assert manifest is not None and manifest.exists()
    assert len(result.archived) == 1
    src, dest = result.archived[0]
    assert src.name == "Mario (Japan).nes"
    assert dest.parent.name == "_retired"
    assert not src.exists()
    assert dest.exists()
    # Kept ROM stayed put
    assert (roms / "nes" / "Mario (USA).nes").exists()

    # Undo
    summary = undo_curation(manifest)
    assert summary["reverted"] == 1
    assert (roms / "nes" / "Mario (Japan).nes").exists()
    assert not dest.exists()
    assert not manifest.exists()


def _curate(*args):
    result = CliRunner().invoke(cli, ["curate", "--regions", "USA,Japan", *args])
    assert result.exit_code == 0, result.output
    return result.output


@pytest.fixture
def two_systems(isolated_config, tmp_path):
    """Two systems, each with a Japanese copy that curate retires."""
    (tmp_path / "hs").mkdir()
    extra = []
    for system, ext in (("nes", "nes"), ("snes", "sfc")):
        extra.append(_make(tmp_path / "roms", system, f"Mario (USA).{ext}", f"Mario (Japan).{ext}")[1])
    cfg = _cfg(tmp_path / "roms")
    cfg.hyperspin_dir = str(tmp_path / "hs")
    save_config(cfg)
    return extra


def test_undo_covers_every_system_of_the_last_run(two_systems, tmp_path):
    first = _make(tmp_path / "roms", "gb", "Tetris (USA).gb", "Tetris (Japan).gb")[1]
    _curate("--system", "gb", "--apply")
    _curate("--all", "--apply")
    assert not first.exists() and not any(p.exists() for p in two_systems)

    _curate("--undo")
    assert all(p.exists() for p in two_systems) and not first.exists()
    _curate("--undo")
    assert first.exists()
    assert curate_mod.list_manifests() == []


def test_undo_with_a_system_leaves_the_rest_of_the_run(two_systems):
    nes, snes = two_systems
    _curate("--all", "--apply")
    _curate("--undo", "--system", "nes")
    assert nes.exists() and not snes.exists()
    _curate("--undo")
    assert snes.exists()


def test_undo_takes_manifests_from_older_versions_one_at_a_time(two_systems):
    nes, snes = two_systems
    _curate("--all", "--apply")
    for path in curate_mod.list_manifests():
        data = json.loads(path.read_text(encoding="utf-8"))
        del data["run"]
        path.write_text(json.dumps(data), encoding="utf-8")
    _curate("--undo")
    assert sorted([nes.exists(), snes.exists()]) == [False, True]
    _curate("--undo")
    assert nes.exists() and snes.exists()


def test_delete_action_removes_files_no_manifest(isolated_config, tmp_path):
    roms = tmp_path / "roms"
    _make(roms, "nes",
          "Mario (USA).nes",
          "Mario (Japan).nes")
    cfg = _cfg(roms)

    groups = curate_system("nes", cfg, preferences=["USA", "Japan"])
    result, manifest = apply_curation(groups, cfg, "nes", action="delete")

    assert manifest is None  # delete is destructive — no undo
    assert len(result.deleted) == 1
    assert result.deleted[0].name == "Mario (Japan).nes"
    assert not (roms / "nes" / "Mario (Japan).nes").exists()
    assert (roms / "nes" / "Mario (USA).nes").exists()


def test_find_latest_manifest_picks_newest(isolated_config, tmp_path):
    curation_dir = curate_mod.CURATION_DIR
    curation_dir.mkdir(parents=True)
    (curation_dir / "curate-20240101_000000.json").write_text(
        '{"moves": []}', encoding="utf-8")
    (curation_dir / "curate-20990101_000000.json").write_text(
        '{"moves": []}', encoding="utf-8")
    latest = find_latest_manifest()
    assert latest is not None
    assert latest.name.endswith("20990101_000000.json")


@pytest.mark.parametrize("title", ["Demon's Crest", "Street Fighter Alpha 3", "Sample Racer"])
@pytest.mark.parametrize("tag", ["(USA) (Beta)", "(USA, Proto)", "(USA) (Demo 2)", "(USA) (demo-playable)", "(USA) [Beta2]"])
def test_only_a_tag_marks_a_prototype_not_the_title(isolated_config, tmp_path, title, tag):
    """A title with such a word made every copy count as one, so the preferred
    region's beta was kept and the finished game retired."""
    roms = tmp_path / "roms"
    _make(roms, "snes", f"{title} {tag}.sfc", f"{title} (Japan).sfc")
    groups = curate_system("snes", _cfg(roms))
    assert [g.keep.name for g in groups] == [f"{title} (Japan).sfc"]


# ─── what must never be lost ─────────────────────────────────────────────────


def _kept_and_retired(roms, names, regions=(), system="nes", **settings):
    _make(roms, system, *names)
    cfg = _cfg(roms)
    for key, value in settings.items():
        setattr(cfg, key, value)
    groups = curate_system(system, cfg, preferences=list(regions))
    return [g.keep.name for g in groups], sorted(p.name for g in groups for p in g.retire)


@pytest.mark.parametrize("names, regions, kept", [
    # short region codes are regions too
    (("Rally (U).nes", "Rally (E).nes", "Rally (J).nes"), (), "Rally (U).nes"),
    (("Rally (US).nes", "Rally (EU).nes", "Rally (JP).nes"), (), "Rally (US).nes"),
    (("Rally (W).nes", "Rally (E).nes"), ("USA",), "Rally (W).nes"),
    (("Rally (JU).nes", "Rally (E).nes"), ("USA",), "Rally (JU).nes"),
    (("Rally (USA).nes", "Rally (Europe).nes"), ("EUR",), "Rally (Europe).nes"),
    # the regions that weren't picked keep the usual order
    (("Rally (USA).nes", "Rally (Japan).nes"), ("Europe",), "Rally (USA).nes"),
    (("Rally (World).nes", "Rally (Japan).nes"), ("USA",), "Rally (World).nes"),
    # an altered copy only when there is nothing else
    (("Rally (USA) (Hack).nes", "Rally (Europe) [!].nes"), (), "Rally (Europe) [!].nes"),
    (("Rally (USA) [b1].nes", "Rally (USA).nes"), (), "Rally (USA).nes"),
    (("Rally (USA) [h1C].nes", "Rally (Japan).nes"), (), "Rally (Japan).nes"),
    (("Rally (USA) [a1].nes", "Rally (USA) [!].nes", "Rally (USA).nes"), (), "Rally (USA) [!].nes"),
    (("Rally (1990)(Example).nes", "Rally (1990)(Example)[u].nes"), (), "Rally (1990)(Example).nes"),
    (("Rally (1990)(GB).nes", "Rally (1990)(US)[b incomplete].nes"), (), "Rally (1990)(GB).nes"),
    (("Rally (1990)(GB).nes", "Rally (1990)(US)[t +3 Group].nes"), (), "Rally (1990)(GB).nes"),
    (("Rally (1990)(GB).nes", "Rally (1990)(US)[cr Group].nes"), (), "Rally (1990)(GB).nes"),
    (("Rally (Europe) [fr].nes", "Rally (Japan).nes"), (), "Rally (Europe) [fr].nes"),
    (("Rally (J) [T+Eng1.9_Group].nes", "Rally (J) [T+Eng1.10_Group].nes"), (), "Rally (J) [T+Eng1.10_Group].nes"),
    # an unlicensed game is no altered copy
    (("Rally (USA) (Unl).nes", "Rally (Japan).nes"), (), "Rally (USA) (Unl).nes"),
])
def test_the_copy_to_keep(isolated_config, tmp_path, names, regions, kept):
    keep, retire = _kept_and_retired(tmp_path / "roms", names, regions)
    assert keep == [kept]
    assert retire == sorted(set(names) - {kept})


@pytest.mark.parametrize("names", [
    ("Block Drop (Tengen).nes", "Block Drop (Nintendo).nes"),
    ("Block Drop (USA).nes", "Block Drop (USA) (Tengen) (Unl).nes"),
    ("Block Drop (U) [!].nes", "Block Drop (Tengen) [!].nes"),
    ("Rally (Japan).nes", "Rally (Japan) [T+Eng1.1_Group].nes"),
    ("Rally (Japan) [T+Fre].nes", "Rally (Japan) [T+Eng].nes"),
])
def test_different_games_and_translations_both_stay(isolated_config, tmp_path, names):
    assert _kept_and_retired(tmp_path / "roms", names) == ([], [])


@pytest.mark.parametrize("names, retired", [
    (("Rally (USA) (Namco).nes", "Rally (Japan).nes"), ["Rally (Japan).nes"]),
    (("Rally (USA) (Virtual Console).nes", "Rally (Europe) (Rumble Version).nes"),
     ["Rally (Europe) (Rumble Version).nes"]),
    (("Rally (U) (PRG0).nes", "Rally (U) (PRG1).nes"), ["Rally (U) (PRG0).nes"]),
    (("Rally (U) (REVA).nes", "Rally (U) (REV01).nes"), ["Rally (U) (REVA).nes"]),
    (("Rally (USA) (SLUS-00001).nes", "Rally (Europe) (SLES-00001).nes"), ["Rally (Europe) (SLES-00001).nes"]),
    (("Rally (USA) (Arcade Collection).nes", "Rally (Canada).nes"), ["Rally (Canada).nes"]),
    (("Rally (USA) (En,Fr,Es).nes", "Rally (Europe) (En,Fr,De).nes"), ["Rally (Europe) (En,Fr,De).nes"]),
    (("Rally (Japan) [T+Eng1.0].nes", "Rally (Japan) [T+Eng1.1] (Beta).nes"), ["Rally (Japan) [T+Eng1.1] (Beta).nes"]),
])
def test_other_tags_still_make_versions_of_one_game(isolated_config, tmp_path, names, retired):
    assert _kept_and_retired(tmp_path / "roms", names)[1] == retired


@pytest.mark.parametrize("ignored", ["Rally (Europe)", "rally (europe)"])
@pytest.mark.parametrize("scope", ["nes", "_global"])
def test_an_ignored_game_is_never_retired(isolated_config, tmp_path, ignored, scope):
    names = ("Rally (USA).nes", "Rally (Europe).nes", "Rally (Japan).nes")
    assert _kept_and_retired(tmp_path / "roms", names, ignore_lists={scope: [ignored]})[1] == ["Rally (Japan).nes"]


def test_ignore_takes_a_rom_file_name(isolated_config, tmp_path):
    _cfg(tmp_path / "roms")
    run = CliRunner().invoke(cli, ["ignore", "add", "Rally (Europe).zip", "--system", "nes"])
    assert run.exit_code == 0, run.output
    config = load_config()
    assert config.is_ignored("Rally (Europe)", "nes")
    assert config.remove_ignore("RALLY (EUROPE)", "nes") and not config.ignore_lists["nes"]


@pytest.fixture
def wheel(isolated_config, tmp_path):
    """``wheel(files, games)``: a system whose wheel lists *games*."""
    def build(files, games, text=None):
        _make(tmp_path / "roms", "nes", *files)
        folder = tmp_path / "hs" / "Databases" / "nes"
        folder.mkdir(parents=True)
        entries = "".join(f'<game name="{g}"><description>{g}</description></game>' for g in games)
        (folder / "nes.xml").write_text(text or f"<menu>{entries}</menu>", encoding="utf-8")
        cfg = _cfg(tmp_path / "roms")
        cfg.hyperspin_dir = str(tmp_path / "hs")
        save_config(cfg)
        return cfg
    return build


@pytest.mark.parametrize("listed, kept", [
    (["rally (europe)"], "Rally (Europe).nes"),
    (["Rally (Beta)"], "Rally (Beta).nes"),
    (["Rally (USA)", "Rally (Europe)"], "Rally (USA).nes"),
    (["Other"], "Rally (USA).nes"),
])
def test_the_copy_the_wheel_starts_is_kept(wheel, listed, kept):
    cfg = wheel(["Rally (USA).nes", "Rally (Europe).nes", "Rally (Beta).nes"], listed)
    group, = curate_system("nes", cfg)
    assert group.keep.name == kept
    assert ("the wheel lists this one" in group.reasons[kept]) == (listed != ["Other"])
    assert ("not in the wheel" in group.reasons["Rally (Beta).nes" if "Beta" not in kept else "Rally (USA).nes"]) == (
        listed != ["Other"])


@pytest.mark.parametrize("problem", ["damaged", "locked"])
def test_a_wheel_that_cannot_be_read_is_left_alone(wheel, tmp_path, monkeypatch, problem):
    wheel(["Rally (USA).nes", "Rally (Europe).nes"], [], text="<menu><game name=" if problem == "damaged" else None)
    if problem == "locked":
        monkeypatch.setattr("spindoctor.database.read_games", Mock(side_effect=PermissionError("in use")))
    run = CliRunner().invoke(cli, ["curate", "--system", "nes", "--apply"])
    assert run.exit_code == 1
    assert "left alone" in run.output
    assert len(list((tmp_path / "roms" / "nes").glob("*.nes"))) == 2


def test_extra_copies_of_every_system_come_with_the_ones_that_cannot_be_read(two_systems, monkeypatch):
    found, unread = curate_mod.find_extra_copies(load_config(), ["nes", "snes"])
    assert [(system, group.retire) for system, group in found] == [
        ("nes", [two_systems[0]]), ("snes", [two_systems[1]])] and unread == {}
    look = curate_mod.find_system_roms
    monkeypatch.setattr(curate_mod, "find_system_roms", lambda system, *args, **options: (
        Mock(side_effect=PermissionError("in use"))() if system == "nes" else look(system, *args, **options)))
    found, unread = curate_mod.find_extra_copies(load_config(), ["nes", "snes"])
    assert [system for system, _group in found] == ["snes"] and unread == {"nes": "in use"}


@pytest.mark.parametrize("action", ["archive", "delete"])
def test_two_old_plans_never_remove_the_last_copy(isolated_config, tmp_path, action):
    copies = _make(tmp_path / "roms", "nes", "Rally (USA).nes", "Rally (Europe).nes", "Rally (Japan).nes")
    cfg = _cfg(tmp_path / "roms")
    plans = [curate_system("nes", cfg, [region]) for region in ("USA", "Europe")]
    for plan in plans:
        apply_curation(plan, cfg, "nes", action=action)
    assert [p.name for p in copies if p.exists()] == ["Rally (USA).nes"]


def test_a_vanished_copy_to_keep_stops_its_title(isolated_config, tmp_path):
    usa, europe = _make(tmp_path / "roms", "nes", "Rally (USA).nes", "Rally (Europe).nes")
    cfg = _cfg(tmp_path / "roms")
    plan = curate_system("nes", cfg)
    usa.unlink()
    result, manifest = apply_curation(plan, cfg, "nes", action="delete")
    assert europe.exists() and manifest is None
    assert "Rally (USA).nes, the copy to keep, is gone" in result.skipped[0][1]


@pytest.mark.parametrize("extensions", [None, [".m3u", ".cue", ".bin"], [".bin"]])
def test_a_playlist_goes_with_every_track(isolated_config, tmp_path, extensions):
    roms = tmp_path / "roms"
    files = {}
    for region in ("USA", "Europe"):
        cues = [f"Rally ({region}) (Disc {n}).cue" for n in (1, 2)]
        files[f"Rally ({region}).m3u"] = "\n".join(cues)
        for cue in cues:
            files[cue] = f'FILE "{cue[:-4]}.bin" BINARY\n'
            files[f"{cue[:-4]}.bin"] = "disc data"
    for path in _make(roms, "Sony PlayStation", *files):
        path.write_text(files[path.name], encoding="utf-8")
    cfg = _cfg(roms)
    if extensions:
        cfg.system_overrides = {"Sony PlayStation": {"rom_extensions": extensions}}
        save_config(cfg)
    group, = curate_system("Sony PlayStation", cfg)
    assert sorted(p.name for p in group.retire) == sorted(n for n in files if "(Europe)" in n)

    # unticking one track keeps the whole game
    cfg.curate_keep_files = {"Sony PlayStation": ["rally (europe) (disc 2).bin"]}
    group, = curate_system("Sony PlayStation", cfg)
    assert group.retire == [] and len(group.spared) == 5


def _discs(roms, sheets, *others, system="Sony PlayStation"):
    """``{"Rally (USA).cue": ["Rally (USA).bin", ...]}``: each sheet with its tracks."""
    folder = roms / system
    _make(roms, system, *others, *{track for tracks in sheets.values() for track in tracks})
    for sheet, tracks in sheets.items():
        (folder / sheet).write_text("".join(f'FILE "{track}" BINARY\n' for track in tracks), encoding="utf-8")
    return folder


@pytest.mark.parametrize("names, listed, left", [
    # the wheel starts one disc of Europe, so its other disc stays too
    (["USA 1", "USA 2", "Europe 1", "Europe 2"], ["Rally (Europe) (Disc 1)"], ["Europe 1", "Europe 2"]),
    # one bad disc makes the whole set the worse one
    (["USA 1 [b1]", "USA 2", "Europe 1", "Europe 2"], [], ["Europe 1", "Europe 2"]),
    # a set that misses a disc replaces none that has it
    (["USA 1", "Europe 1", "Europe 2"], [], ["Europe 1", "Europe 2"]),
    (["USA 1", "Europe 1", "Europe 2"], ["Rally (USA) (Disc 1)"], ["USA 1", "Europe 1", "Europe 2"]),
    # within a region, each disc has its newest revision
    (["USA 1", "USA 1 (Rev 1)", "USA 2", "Japan 1", "Japan 2"], [], ["USA 1 (Rev 1)", "USA 2"]),
    # an English patch of disc 1 needs the Japanese disc 2
    (["USA 1", "USA 2", "Japan 1 [T+Eng]", "Japan 2"], [], ["USA 1", "USA 2", "Japan 1 [T+Eng]", "Japan 2"]),
])
def test_discs_of_one_region_stay_together(wheel, tmp_path, names, listed, left):
    def file(name):
        region, disc, *tags = name.split(" ", 2)
        return " ".join([f"Rally ({region}) (Disc {disc})", *tags]) + ".nes"
    cfg = wheel([file(name) for name in names], listed)
    apply_curation(curate_system("nes", cfg), cfg, "nes", action="delete")
    assert sorted(p.name for p in (tmp_path / "roms" / "nes").iterdir()) == sorted(map(file, left))


def test_an_ignored_disc_game_keeps_its_tracks(isolated_config, tmp_path):
    # only .bin is in the list of file types
    _discs(tmp_path / "roms", {f"Rally ({r}).cue": [f"Rally ({r}) (Track {n}).bin" for n in (1, 2)]
                               for r in ("USA", "Europe")}, system="PlayStation 2")
    cfg = _cfg(tmp_path / "roms")
    cfg.system_overrides = {"PlayStation 2": {"rom_extensions": [".bin"]}}
    save_config(cfg)
    group, = curate_system("PlayStation 2", cfg)
    assert [p.name for p in group.retire] == [
        "Rally (Europe) (Track 1).bin", "Rally (Europe) (Track 2).bin", "Rally (Europe).cue"]
    cfg.ignore_lists = {"PlayStation 2": ["Rally (Europe)"]}
    assert curate_system("PlayStation 2", cfg) == []


@pytest.mark.parametrize("stays", [{}, {"curate_keep_files": {"Sony PlayStation": ["Rally (Europe) (Rev 1).cue"]}},
                                   {"ignore_lists": {"Sony PlayStation": ["Rally (Europe) (Rev 1)"]}}])
def test_a_shared_track_stays_with_the_game_that_stays(isolated_config, tmp_path, stays):
    folder = _discs(tmp_path / "roms", {
        "Rally (Europe).cue": ["Rally (Europe).bin", "Rally (Europe) (Track 2).bin"],
        "Rally (Europe) (Rev 1).cue": ["Rally (Europe) (Rev 1).bin", "Rally (Europe) (Track 2).bin"],
    }, *["Rally (USA).chd"] * bool(stays))
    cfg = _cfg(tmp_path / "roms")
    for key, value in stays.items():
        setattr(cfg, key, value)
    apply_curation(curate_system("Sony PlayStation", cfg), cfg, "Sony PlayStation", action="delete")
    assert {p.name for p in folder.iterdir()} == {
        "Rally (Europe) (Rev 1).cue", "Rally (Europe) (Rev 1).bin", "Rally (Europe) (Track 2).bin",
        *["Rally (USA).chd"] * bool(stays)}


def test_a_disc_with_a_missing_track_replaces_nothing(wheel, tmp_path):
    cfg = wheel(["Rally (Europe).bin"], [])
    cfg.system_overrides = {"nes": {"rom_extensions": [".cue"]}}
    save_config(cfg)
    folder = tmp_path / "roms" / "nes"
    for region in ("USA", "Europe"):
        (folder / f"Rally ({region}).cue").write_text(f'FILE "Rally ({region}).bin" BINARY\n', encoding="utf-8")
    group, = curate_system("nes", cfg)
    assert group.keep.name == "Rally (Europe).cue"
    assert "a track or disc is missing" in group.reasons["Rally (USA).cue"]
    wheel_file = tmp_path / "hs" / "Databases" / "nes" / "nes.xml"
    wheel_file.write_text('<menu><game name="Rally (USA)"/></menu>', encoding="utf-8")
    assert curate_system("nes", cfg) == []


def test_another_wheel_with_the_same_folder_keeps_its_copy(wheel, tmp_path):
    cfg = wheel(["Rally (USA).zip", "Rally (Europe).zip", "Rally (Japan).zip"], ["Rally (USA)"])
    other = tmp_path / "hs" / "Databases" / "famicom" / "famicom.xml"
    other.parent.mkdir()
    other.write_text('<menu><game name="Rally (Europe)"/></menu>', encoding="utf-8")
    settings = tmp_path / "rl" / "Settings"
    for system in ("nes", "famicom"):
        (settings / system).mkdir(parents=True)
        (settings / system / "Emulators.ini").write_text(
            f"[ROMS]\nDefault_Emulator=RA\nRom_Path={tmp_path / 'roms' / 'nes'}\n", encoding="utf-8")
    (settings / "Global Emulators.ini").write_text("[RA]\nEmu_Path=ra.exe\nRom_Extension=zip\n", encoding="utf-8")
    cfg.rocketlauncher_dir = str(tmp_path / "rl")
    save_config(cfg)
    group, = curate_system("nes", cfg)
    assert [p.name for p in group.retire] == ["Rally (Japan).zip"]


def test_tracks_stay_when_their_sheet_cannot_be_moved(isolated_config, tmp_path, monkeypatch):
    sheet, track, *_ = _make(tmp_path / "roms", "Sony PlayStation", "Rally (Europe).cue", "Rally (Europe).bin", "Rally (USA).chd")
    sheet.write_text('FILE "Rally (Europe).bin" BINARY\n', encoding="utf-8")
    cfg = _cfg(tmp_path / "roms")
    unlink = type(sheet).unlink

    def locked(path, *args, **kwargs):
        if path.name == sheet.name:
            raise PermissionError("in use")
        unlink(path, *args, **kwargs)
    monkeypatch.setattr(type(sheet), "unlink", locked)
    apply_curation(curate_system("Sony PlayStation", cfg), cfg, "Sony PlayStation", action="delete")
    assert sheet.exists() and track.exists()


@pytest.mark.parametrize("action", ["archive", "delete"])
def test_a_file_that_stayed_is_named_and_fails_the_run(wheel, tmp_path, monkeypatch, action):
    wheel(["Rally (USA).nes", "Rally (Europe).nes"], [])

    def locked(*args, **kwargs):
        raise PermissionError("in use")
    monkeypatch.setattr(curate_mod.shutil, "move", locked)
    monkeypatch.setattr(type(tmp_path), "unlink", locked)
    run = CliRunner().invoke(cli, ["curate", "--system", "nes", "--apply", "--yes", "--action", action])
    assert run.exit_code == 1
    assert "Rally (Europe).nes" in run.output and "in use" in run.output
    assert "curation complete" not in run.output


def test_files_from_limits_the_run_to_what_was_shown(wheel, tmp_path):
    names = ["Rally (USA).nes", "Rally (Europe).nes", "Rally (Japan).nes"]
    wheel(names, [])
    usa, europe, japan = (tmp_path / "roms" / "nes" / name for name in names)
    shown = tmp_path / "shown.txt"
    shown.write_text(f"{europe}\n{usa}\n", encoding="utf-8-sig")
    args = ["curate", "--system", "nes", "--files-from", str(shown)]
    run = CliRunner().invoke(cli, args)
    assert run.exit_code == 0 and europe.exists()
    run = CliRunner().invoke(cli, [*args, "--apply"])
    # the copy that is kept now was on the list: it stays, and is named
    assert run.exit_code == 1 and "Rally (USA).nes" in run.output
    assert usa.exists() and japan.exists() and not europe.exists()


@pytest.mark.parametrize("named", ["Rally (Europe).cue", "Rally (Europe).bin"])
def test_files_from_takes_a_disc_only_as_a_whole(wheel, tmp_path, named):
    wheel(["Rally (USA).nes", "Rally (Europe).bin"], [])
    folder = tmp_path / "roms" / "nes"
    (folder / "Rally (Europe).cue").write_text('FILE "Rally (Europe).bin" BINARY\n', encoding="utf-8")
    cfg = load_config()
    cfg.system_overrides = {"nes": {"rom_extensions": [".nes", ".cue"]}}
    save_config(cfg)
    shown = tmp_path / "shown.txt"
    shown.write_text(str(folder / named), encoding="utf-8")
    run = CliRunner().invoke(cli, ["curate", "--system", "nes", "--files-from", str(shown), "--apply"])
    assert run.exit_code == 1 and named in run.output
    assert len(list(folder.iterdir())) == 3


def test_names_show_their_tags_and_what_the_wheel_loses(wheel, monkeypatch):
    wheel(["Rally (USA) [!].nes", "Rally (USA) [b1].nes"], ["Rally (USA) [!]", "Rally (USA) [b1]"])
    monkeypatch.setattr(cli_mod, "console", Console(width=300, file=sys.stdout))
    with CliRunner().isolation() as (out, *_):
        cli_mod.console.file = sys.stdout
        cli(["curate", "--system", "nes", "--apply"], standalone_mode=False)
        text = out.getvalue().decode("utf-8")
    assert "archived Rally (USA) [b1].nes" in text
    assert re.search(r"Rally \(USA\) \[!\]\.nes +Rally \(USA\) \[b1\]\.nes .*that entry won't start any more", text)


def test_a_damaged_manifest_moves_nothing(wheel, tmp_path):
    wheel(["Rally (USA).nes", "Rally (Europe).nes", "Rally (Japan).nes"], [])
    _curate("--system", "nes", "--apply")
    manifest = find_latest_manifest()
    data = json.loads(manifest.read_text(encoding="utf-8"))
    del data["moves"][0]["src"]
    manifest.write_text(json.dumps(data), encoding="utf-8")
    run = CliRunner().invoke(cli, ["curate", "--undo"])
    assert run.exit_code == 1 and "is damaged" in run.output
    assert len(list((tmp_path / "roms" / "nes" / "_retired").iterdir())) == 2


def test_undo_takes_one_manifest(two_systems):
    nes, snes = two_systems
    _curate("--all", "--apply")
    name = next(m.name for m in curate_mod.list_manifests() if curate_mod.manifest_summary(m)["system"] == "nes")
    output = _curate("--undo", "--manifest", name)
    assert "nes, 1 file(s) archived" in output
    assert nes.exists() and not snes.exists()
    run = CliRunner().invoke(cli, ["curate", "--undo", "--manifest", name])
    assert run.exit_code == 1 and "may have been undone already" in run.output
    assert not snes.exists()
    # without --undo it would have been a run of its own
    run = CliRunner().invoke(cli, ["curate", "--manifest", name, "--all"])
    assert run.exit_code == 2


def test_a_system_in_other_capitals_has_the_same_settings(wheel):
    wheel(["Rally (USA).nes", "Rally (Europe).nes", "Rally (Japan).nes"], [])
    cfg = load_config()
    cfg.ignore_lists = {"nes": ["Rally (Europe)"]}
    cfg.curate_keep_files = {"nes": ["Rally (Japan).nes"]}
    save_config(cfg)
    output = _curate("--system", "NES")
    assert "you unticked them in the preview: Rally (Japan).nes" in " ".join(output.split())
    assert "nothing to curate" in output


def test_a_copy_is_not_removed_through_another_path_to_it(isolated_config, tmp_path):
    only, = _make(tmp_path / "roms", "nes", "Rally (USA).nes")
    link = tmp_path / "same"
    try:
        link.symlink_to(only.parent, target_is_directory=True)
    except OSError:
        pytest.skip("no links here")
    group = curate_mod.CurationGroup(title="rally", keep=only, retire=[link / only.name])
    apply_curation([group], _cfg(tmp_path / "roms"), "nes", action="delete")
    assert only.exists()
