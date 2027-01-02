"""CliRunner smoke pass over the read-only / dry-run-by-default CLI surface.

The 2.0 audit flagged that 60+ CLI commands had zero CliRunner coverage —
even the ones that ship as the cabinet owner's first line of defense
(`doctor`, `audit`, `inspect`, `find-dupes`). The existing
`test_dry_run_gates.py` pins the apply-vs-dry-run polarity for the
destructive subset; this file is the complement: it exercises the
read-only commands end-to-end against the same realistic NES fixture so
a regression that crashes the command outright (import error, missing
flag, wrong _cfg() plumbing) gets caught at PR time instead of by
someone running `spindoctor doctor` on a fresh cab.

Pinned-but-thin: the assertions only check exit code and that the
command emitted *something*. Per-command behavior belongs in the
dedicated unit-test files (test_audit.py, test_health.py, …); this
file's job is to guarantee the CLI plumbing for each command stays
unbroken.
"""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from click.testing import CliRunner

from spindoctor._findings import CLEAN, MINOR, PROBLEMS
from spindoctor.cli import cli
from spindoctor.config import Config, save_config
from spindoctor.database import GameEntry, HyperspinDatabase, load_database
from tests.helpers import build_nes_library as _build_nes_library


def _closing(output):
    """The problems and the minor findings a check's *output* ends with, each "" for none."""
    lines = output.splitlines()
    found = tuple(next((line[len(start):].rstrip(" .") for line in reversed(lines) if line.startswith(start)), "")
                  for start in (PROBLEMS, MINOR))
    assert any(found) or CLEAN in lines, output
    return found


# ─── audit ───────────────────────────────────────────────────────────────────


def test_audit_single_system_exits_clean(tmp_path, config_home):
    """`audit --system nes` is the cabinet owner's primary diagnostic.

    Untested at the CLI level until now — every other audit assertion
    lives at the library layer in `audit.py`. Verifies the command
    plumbs through and emits a report rather than crashing on import
    or option-parsing.
    """
    _build_nes_library(tmp_path)
    runner = CliRunner()
    result = runner.invoke(cli, ["audit", "--system", "nes"])
    assert result.exit_code == 0, result.output
    assert "nes" in result.output.lower()


def test_audit_json_says_what_a_system_lacks(tmp_path, config_home):
    cfg = _build_nes_library(tmp_path)
    save_config(replace(cfg, ignore_lists={"nes": ["contra"]}))
    database = load_database("nes", cfg.databases_dir)
    mario = database.games()["mario"]
    mario.year = ""
    database.update_game(mario)
    database.save(backup=False)
    roms = Path(cfg.roms_dir) / "nes"
    (roms / "zelda.nes").rename(roms / "metroid.nes")
    result = CliRunner().invoke(cli, ["audit", "--all", "--json"])
    system, = json.loads(result.stdout)
    assert (system["system"], system["games"], system["without_rom"]) == ("nes", 2, ["zelda"])
    assert system["new_roms"] == ["metroid"]
    games = {g["game"]: g for g in system["missing"]}
    assert sorted(games) == ["mario", "zelda"]
    assert games["mario"]["info"] == ["year"] and "video" in games["mario"]["media"]
    assert "wheel" not in games["mario"]["media"]


def test_audit_all_systems_exits_clean(tmp_path, config_home):
    _build_nes_library(tmp_path)
    runner = CliRunner()
    result = runner.invoke(cli, ["audit", "--all"])
    assert result.exit_code == 0, result.output


def test_audit_ends_with_what_it_found(tmp_path, config_home):
    """A cabinet without games or ROMs was once called ready: an
    audit exits with 0 whatever it finds, and nothing else gave the total."""
    def last_lines():
        result = CliRunner().invoke(cli, ["audit", "--all"])
        assert result.exit_code == 0, result.output
        return _closing(result.output)

    cfg = _build_nes_library(tmp_path)
    problems, minor = last_lines()
    assert problems == "" and "3 games miss pictures, videos, or sounds" in minor

    (tmp_path / "roms" / "nes" / "zelda.nes").unlink()
    (tmp_path / "roms" / "nes" / "Extra Game.nes").write_text("rom", encoding="utf-8")
    broken = tmp_path / "hs" / "Databases" / "snes" / "snes.xml"
    broken.parent.mkdir()
    broken.write_bytes(b"")
    problems, minor = last_lines()
    assert problems == "1 game has no ROM, 1 wheel wasn't checked"
    assert "1 ROM isn't on its wheel" in minor

    broken.unlink()
    for rom in (tmp_path / "roms" / "nes").iterdir():
        rom.unlink()
    (cfg.databases_dir / "nes" / "nes.xml").write_text("<menu/>", encoding="utf-8")
    assert last_lines() == ("there are no games", "")


# ─── inspect ─────────────────────────────────────────────────────────────────


def test_inspect_single_game_exits_clean(tmp_path, config_home):
    """`inspect --system nes --game mario` is the deep-dive companion to
    `audit`; the GUI's Diagnose tab now surfaces it. Pin the plumbing.
    """
    _build_nes_library(tmp_path)
    runner = CliRunner()
    result = runner.invoke(
        cli, ["inspect", "--system", "nes", "--game", "mario"],
    )
    assert result.exit_code == 0, result.output
    assert "mario" in result.output.lower()


def test_inspect_all_games_exits_clean(tmp_path, config_home):
    _build_nes_library(tmp_path)
    runner = CliRunner()
    result = runner.invoke(
        cli, ["inspect", "--system", "nes", "--all"],
    )
    assert result.exit_code == 0, result.output


# ─── find-dupes ──────────────────────────────────────────────────────────────


def test_find_dupes_single_system_exits_clean(tmp_path, config_home):
    _build_nes_library(tmp_path)
    runner = CliRunner()
    result = runner.invoke(cli, ["find-dupes", "--system", "nes"])
    assert result.exit_code == 0, result.output


def test_find_dupes_cross_systems_exits_clean(tmp_path, config_home):
    """Cross-systems mode added a dedicated GUI button — needs CLI coverage."""
    _build_nes_library(tmp_path)
    runner = CliRunner()
    result = runner.invoke(cli, ["find-dupes", "--all", "--cross-systems"])
    assert result.exit_code == 0, result.output



# ─── find-orphan-media (dry-run is the default) ──────────────────────────────


def test_find_orphan_media_dry_run_exits_clean(tmp_path, config_home):
    _build_nes_library(tmp_path)
    runner = CliRunner()
    result = runner.invoke(cli, ["find-orphan-media", "--system", "nes"])
    assert result.exit_code == 0, result.output


# ─── cleanup audit ───────────────────────────────────────────────────────────


def test_cleanup_audit_exits_clean(config_home):
    """`cleanup audit` walks ~/.spindoctor — fixture re-homes that root so
    we report on an empty tree rather than the developer's real cache.
    """
    runner = CliRunner()
    result = runner.invoke(cli, ["cleanup", "audit"])
    assert result.exit_code == 0, result.output


# ─── report ──────────────────────────────────────────────────────────────────


def test_report_summary_exits_clean(tmp_path, config_home):
    _build_nes_library(tmp_path)
    runner = CliRunner()
    result = runner.invoke(cli, ["report", "--system", "nes"])
    assert result.exit_code == 0, result.output


def test_report_csv_writes_file(tmp_path, config_home):
    """CSV mode plumbs through --output and writes a file. Untested before."""
    _build_nes_library(tmp_path)
    out_csv = tmp_path / "report.csv"
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["report", "--system", "nes",
         "--format", "csv", "--output", str(out_csv)],
    )
    assert result.exit_code == 0, result.output
    assert out_csv.exists()


# ─── doctor ──────────────────────────────────────────────────────────────────


def test_doctor_runs_against_clean_install(tmp_path, config_home):
    """Doctor on a healthy fixture should not crash; exit code 0 or 2
    (FAIL) are both acceptable here because the synthetic library is
    intentionally minimal and may legitimately fail some checks (e.g.
    no MAME binary on this dev box). The point is to prove the command
    runs end-to-end rather than to pin the diagnosis verdict.
    """
    _build_nes_library(tmp_path)
    runner = CliRunner()
    result = runner.invoke(cli, ["doctor"])
    assert result.exit_code in (0, 2), result.output
    assert "SpinDoctor health" in result.output or "health" in result.output.lower()
    problems, minor = _closing(result.output)
    assert ("check" in problems) is (result.exit_code == 2) and "warning" in minor


# ─── tools-audit ─────────────────────────────────────────────────────────────


def test_tools_audit_exits_clean(tmp_path, config_home):
    """`tools-audit` is read-only; given --extra-path to an empty tmp dir
    it should walk it and emit a report without touching real PATH.
    """
    _build_nes_library(tmp_path)
    empty = tmp_path / "empty-tools-tree"
    empty.mkdir()
    runner = CliRunner()
    result = runner.invoke(
        cli, ["tools-audit", "--extra-path", str(empty), "--max-depth", "1"],
    )
    assert result.exit_code == 0, result.output


# ─── systems ─────────────────────────────────────────────────────────────────


def test_systems_lists_configured_system(tmp_path, config_home):
    """`systems` is the simplest read-only command but had no CLI coverage."""
    _build_nes_library(tmp_path)
    runner = CliRunner()
    result = runner.invoke(cli, ["systems"])
    assert result.exit_code == 0, result.output
    assert "nes" in result.output.lower()


# ─── update-db dry-run gate ──────────────────────────────────────────────────


def test_update_db_dry_run_does_not_modify_xml(tmp_path, config_home):
    """`update-db` without `--apply` is the most-load-bearing dry-run gate
    on the metadata side. A regression that flips its default polarity
    would silently rewrite the cabinet's HyperSpin XML on first invocation.
    """
    cfg = _build_nes_library(tmp_path)
    hs_dir = Path(cfg.hyperspin_dir)
    xml_path = hs_dir / "Databases" / "nes" / "nes.xml"
    before = xml_path.read_bytes()

    # Plant a new ROM that's *not* in the XML so update-db has work to do.
    (Path(cfg.roms_dir) / "nes" / "metroid.nes").write_text("rom", encoding="utf-8")

    runner = CliRunner()
    result = runner.invoke(cli, ["update-db", "--system", "nes"])

    assert result.exit_code == 0, result.output
    assert xml_path.read_bytes() == before, "update-db touched the XML without --apply"


# ─── add-system dry-run gate ─────────────────────────────────────────────────


def test_add_system_dry_run_does_not_create_dirs(tmp_path, config_home):
    """Snapshot configured roots, independent of the proposed folder spelling."""
    cfg = _build_nes_library(tmp_path)
    roms_dir = Path(cfg.roms_dir)
    hs_dir = Path(cfg.hyperspin_dir)
    roots = (roms_dir, hs_dir, config_home)

    def snapshot():
        return {
            str(p): p.read_bytes() if p.is_file() else None
            for root in roots for p in (root, *root.rglob("*"))
        }

    before = snapshot()

    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["add-system", "Super Nintendo",
         "--no-system-media", "--no-game-media", "--no-db", "--no-menu"],
    )

    assert result.exit_code == 0, result.output
    assert "Super Nintendo" in result.output
    assert "DRY RUN" in result.output
    assert snapshot() == before, "add-system changed configured roots without --apply"


@pytest.mark.parametrize("command,option", [
    ("fetch-meta", "--skip-ambiguous"),
    ("fetch-media", "--skip-ambiguous"),
    ("add-pc-system", "--no-interactive"),
    ("pc-rename", "--no-interactive"),
], ids=[
    "fetch-meta-skip-ambiguous",
    "fetch-media-skip-ambiguous",
    "add-pc-system-no-interactive",
    "pc-rename-no-interactive",
])
def test_cli_flag_is_registered(command, option):
    """Pin the flags the GUI relies on to keep its subprocesses
    non-interactive: --skip-ambiguous on fetch-meta/fetch-media (avoids
    hanging on stdin for ambiguous matches) and --no-interactive on
    add-pc-system/pc-rename (avoids the input() prompt in
    pc_titles.review_titles). A help-output check is enough to pin the
    wiring without firing a real network call.
    """
    result = CliRunner().invoke(cli, [command, "--help"])
    assert result.exit_code == 0, result.output
    assert option in result.output


def test_matcher_choose_match_skip_ambiguous_returns_none():
    """choose_match(skip_ambiguous=True) must return None for ambiguous
    candidate lists rather than auto-picking or prompting."""
    from spindoctor.matcher import choose_match
    from spindoctor.scraper import GameMetadata

    cands = [
        GameMetadata(name="Game A", source_id="1", match_score=0.9),
        GameMetadata(name="Game B", source_id="2", match_score=0.8),
    ]
    # Cache empty (system name unlikely to collide with anything real)
    result = choose_match(
        "Ambiguous ROM Name (xyz)", cands,
        "TestSystemForSkipAmbiguousFlag",
        skip_ambiguous=True,
    )
    assert result is None


# ─── fetch-meta --game bypass ─────────────────────────────────────────────────


def test_fetch_meta_game_flag_processes_complete_game(tmp_path, config_home, monkeypatch):
    """When --game names a game whose metadata is already complete,
    fetch-meta must re-fetch it rather than printing 'not found'.

    Before this fix the function filtered via db.iter_incomplete() and then
    applied the --game filter, so a complete game always fell through to the
    'not found or already complete' error even though the user explicitly
    asked for it by name.
    """
    import spindoctor.scraper as scraper_mod
    from spindoctor.scraper import GameMetadata

    roms_dir = tmp_path / "roms"
    hs_dir = tmp_path / "hs"
    (roms_dir / "nes").mkdir(parents=True)
    db_dir = hs_dir / "Databases" / "nes"
    db_dir.mkdir(parents=True)

    # Game with ALL metadata fields populated — iter_incomplete() skips it.
    game = GameEntry(
        name="mario",
        description="Super Mario Bros",
        manufacturer="Nintendo",
        year="1985",
        genre="Platformer",
        rating="E",
    )
    db = HyperspinDatabase("nes", db_dir / "nes.xml")
    db.upsert_game(game)
    db.save()

    cfg = Config()
    cfg.roms_dir = str(roms_dir)
    cfg.hyperspin_dir = str(hs_dir)
    cfg.screenscraper_user = "u"
    cfg.screenscraper_password = "p"
    save_config(cfg)

    fetched: list[str] = []

    class _FakeClient:
        source_name = "screenscraper"
        _cache = None

        def fetch_with_search(self, game_name, system_name, threshold=0.80):
            fetched.append(game_name)
            return [GameMetadata(name=game_name, match_score=1.0)]

    monkeypatch.setattr(scraper_mod, "build_client", lambda *_a, **_kw: _FakeClient())

    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["fetch-meta", "--system", "nes", "--game", "mario", "--skip-ambiguous", "--apply"],
    )

    assert result.exit_code == 0, result.output
    # "not found in ... database" would mean the bypass didn't work.
    assert "not found in" not in result.output.lower()
    assert "mario" in fetched, "fetch_with_search was never called for mario"


# ─── audit CSV download_log columns ──────────────────────────────────────────


def test_write_audit_csv_includes_download_log_columns(tmp_path):
    """When a download_log is supplied, _write_audit_csv appends one
    ``{slot}_result`` column per media type recording what fetch-media
    did to each slot (downloaded / existing / no_url / …).
    """
    import csv

    from spindoctor.cli import _write_audit_csv
    from spindoctor.audit import GameAuditEntry, MediaStatus, SystemAuditResult
    from spindoctor.config import MEDIA_TYPES

    entry = GameAuditEntry(
        rom_name="mario",
        in_database=True,
        rom_exists=True,
        db_entry=None,
        media=MediaStatus(),
    )
    audit_result = SystemAuditResult(system_name="nes", entries=[entry])

    download_log = {
        ("nes", "mario"): {
            "wheel": "downloaded",
            "background": "existing",
            "video": "no_url",
        }
    }

    out = tmp_path / "audit.csv"
    _write_audit_csv([audit_result], out, download_log=download_log)

    with open(out, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        rows = list(reader)

    # First row is the one real game; the rows after it are the
    # consolidated "missing media" footer section — mario's "no_url"
    # video this run means that footer is non-empty here. See
    # test_audit_export_scoping.py for dedicated footer coverage.
    row = rows[0]
    assert "wheel_result" in row
    assert row["wheel_result"] == "downloaded"
    assert row["background_result"] == "existing"
    assert row["video_result"] == "no_url"
    # Slots not in the log get an empty string.
    for t in MEDIA_TYPES:
        assert f"{t}_result" in row


def test_raise_if_tgdb_error_raises_on_non_200_code():
    """_raise_if_tgdb_error must raise MetadataError when the TGDB JSON body
    contains a non-200 'code' field — TGDB's in-band auth/error signaling."""
    from spindoctor.scraper import MetadataError, _raise_if_tgdb_error

    try:
        _raise_if_tgdb_error({"code": 401, "status": "Unauthorized"})
        assert False, "should have raised"
    except MetadataError as e:
        assert "401" in str(e)

    try:
        _raise_if_tgdb_error({"code": 403, "status": "Forbidden"})
        assert False, "should have raised"
    except MetadataError as e:
        assert "403" in str(e)


def test_raise_if_tgdb_error_silent_on_clean_response():
    """_raise_if_tgdb_error must not raise for normal TGDB responses."""
    from spindoctor.scraper import _raise_if_tgdb_error

    _raise_if_tgdb_error({})
    _raise_if_tgdb_error({"code": 200, "data": {"games": []}})
    _raise_if_tgdb_error({"data": {"games": [{"id": 1}]}})


def test_raise_if_ss_error_raises_on_erreur_key():
    """_raise_if_ss_error must raise MetadataError when the SS response JSON
    contains an 'erreur' key — the standard SS format for quota/auth errors
    returned as HTTP 200."""
    from spindoctor.scraper import MetadataError, _raise_if_ss_error

    try:
        _raise_if_ss_error({"erreur": "Erreur : Quota journalier atteint"})
        assert False, "should have raised"
    except MetadataError as e:
        assert "Quota" in str(e)


def test_raise_if_ss_error_silent_on_clean_response():
    """_raise_if_ss_error must not raise for a normal (no-error) SS response."""
    from spindoctor.scraper import _raise_if_ss_error

    # Should not raise for typical clean responses.
    _raise_if_ss_error({})
    _raise_if_ss_error({"response": {"jeu": {}}})
    _raise_if_ss_error({"response": {"jeux": []}})


def test_is_fatal_scraper_error_detects_quota_and_server_errors():
    """_is_fatal_scraper_error must return True for quota/500 patterns and
    False for genuine 'no match' situations."""
    from spindoctor.cli import _is_fatal_scraper_error

    assert _is_fatal_scraper_error("ScreenScraper API error: Erreur : Quota journalier atteint")
    assert _is_fatal_scraper_error("ScreenScraper: ScreenScraper fetch failed: 500 Server Error")
    assert _is_fatal_scraper_error("ScreenScraper: ScreenScraper search failed: 429 Client Error")
    assert not _is_fatal_scraper_error("ScreenScraper fetch failed: JSONDecodeError at offset 0")
    assert not _is_fatal_scraper_error("TheGamesDB: no results returned")


# ─── game remove --remove-pclauncher ─────────────────────────────────────────


def _build_pc_library(tmp_path: Path) -> tuple[Config, Path]:
    """A minimal PC Games system: one XML entry + one PCLauncher INI.

    Returns (config, pclauncher_ini_path).
    """
    hs_dir = tmp_path / "hs"
    rl_dir = tmp_path / "rl"
    db_dir = hs_dir / "Databases" / "PC Games"
    db_dir.mkdir(parents=True)
    ini_dir = rl_dir / "Modules" / "PCLauncher" / "PC Games"
    ini_dir.mkdir(parents=True)

    db = HyperspinDatabase("PC Games", db_dir / "PC Games.xml")
    db.upsert_game(GameEntry(name="Peglin", description="Peglin"))
    db.save()

    ini_path = ini_dir / "Peglin.ini"
    ini_path.write_text("[Peglin]\nApplication=J:\\Games\\Peglin\\Peglin.exe\n",
                        encoding="utf-8")

    roms_dir = tmp_path / "roms" / "PC Games"
    roms_dir.mkdir(parents=True)

    cfg = Config()
    cfg.hyperspin_dir = str(hs_dir)
    cfg.rocketlauncher_dir = str(rl_dir)
    cfg.roms_dir = str(tmp_path / "roms")
    save_config(cfg)
    return cfg, ini_path


def test_game_remove_pclauncher_deletes_ini_with_apply(tmp_path, config_home):
    """game remove --remove-pclauncher --apply deletes the PCLauncher INI
    in addition to removing the XML entry."""
    _cfg, ini_path = _build_pc_library(tmp_path)
    assert ini_path.exists()

    runner = CliRunner()
    result = runner.invoke(cli, [
        "game", "remove",
        "--system", "PC Games",
        "Peglin",
        "--remove-pclauncher",
        "--apply",
    ])
    assert result.exit_code == 0, result.output
    assert not ini_path.exists(), "PCLauncher INI should have been deleted"
    assert "Deleted" in result.output or "deleted" in result.output.lower()


def test_game_remove_pclauncher_dry_run_does_not_delete(tmp_path, config_home):
    """Without --apply the INI is preserved and a 'would delete' preview is shown."""
    _cfg, ini_path = _build_pc_library(tmp_path)

    runner = CliRunner()
    result = runner.invoke(cli, [
        "game", "remove",
        "--system", "PC Games",
        "Peglin",
        "--remove-pclauncher",
    ])
    assert result.exit_code == 0, result.output
    assert ini_path.exists(), "INI must not be deleted in dry-run"
    assert "would delete" in result.output.lower()


def test_game_remove_pclauncher_missing_ini_is_skipped(tmp_path, config_home):
    """If the PCLauncher INI doesn't exist, --remove-pclauncher is a silent no-op."""
    _cfg, ini_path = _build_pc_library(tmp_path)
    ini_path.unlink()   # remove it before running the command

    runner = CliRunner()
    result = runner.invoke(cli, [
        "game", "remove",
        "--system", "PC Games",
        "Peglin",
        "--remove-pclauncher",
        "--apply",
    ])
    assert result.exit_code == 0, result.output
    assert "not found" in result.output.lower() or "skipped" in result.output.lower()


def test_game_remove_without_pclauncher_flag_leaves_ini(tmp_path, config_home):
    """Without --remove-pclauncher the INI is untouched even with --apply."""
    _cfg, ini_path = _build_pc_library(tmp_path)

    runner = CliRunner()
    result = runner.invoke(cli, [
        "game", "remove",
        "--system", "PC Games",
        "Peglin",
        "--apply",
    ])
    assert result.exit_code == 0, result.output
    assert ini_path.exists(), "INI must be untouched without --remove-pclauncher"


# ─── game save-order ─────────────────────────────────────────────────────────


def _build_ordered_library(tmp_path: Path) -> tuple[Config, Path]:
    """Three-game system in alphabetical order for reorder tests."""
    hs_dir = tmp_path / "hs"
    db_dir = hs_dir / "Databases" / "MAME"
    db_dir.mkdir(parents=True)
    roms_dir = tmp_path / "roms"
    roms_dir.mkdir(parents=True)

    db = HyperspinDatabase("MAME", db_dir / "MAME.xml")
    for name in ("1942", "Contra", "Zelda"):
        db.upsert_game(GameEntry(name=name, description=name))
    db.save()

    cfg = Config()
    cfg.hyperspin_dir = str(hs_dir)
    cfg.roms_dir = str(roms_dir)
    save_config(cfg)
    return cfg, db_dir / "MAME.xml"


def test_game_save_order_applies_custom_order(tmp_path, config_home):
    """game save-order --apply reorders games to match the order file."""
    _cfg, db_path = _build_ordered_library(tmp_path)

    order_file = tmp_path / "order.txt"
    order_file.write_text("Zelda\n1942\nContra\n", encoding="utf-8")

    runner = CliRunner()
    result = runner.invoke(cli, [
        "game", "save-order",
        "--system", "MAME",
        "--order-file", str(order_file),
        "--apply",
    ], catch_exceptions=False)
    assert result.exit_code == 0, result.output

    db = HyperspinDatabase("MAME", db_path)
    db.load()
    names = [g.name for g in db.iter_xml_order()]
    assert names == ["Zelda", "1942", "Contra"]


def test_game_save_order_dry_run_does_not_write(tmp_path, config_home):
    """Without --apply, game save-order must not change the XML."""
    _cfg, db_path = _build_ordered_library(tmp_path)
    original = db_path.read_bytes()

    order_file = tmp_path / "order.txt"
    order_file.write_text("Zelda\n1942\nContra\n", encoding="utf-8")

    runner = CliRunner()
    result = runner.invoke(cli, [
        "game", "save-order",
        "--system", "MAME",
        "--order-file", str(order_file),
    ], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert "DRY RUN" in result.output
    assert "#3 → #1  Zelda" in result.output
    assert db_path.read_bytes() == original, "XML must not be written in dry-run"


def test_game_save_order_unlisted_games_appended(tmp_path, config_home):
    """Games absent from the order file are appended, not dropped."""
    _cfg, db_path = _build_ordered_library(tmp_path)

    order_file = tmp_path / "order.txt"
    order_file.write_text("Contra\n", encoding="utf-8")  # only one of three

    runner = CliRunner()
    result = runner.invoke(cli, [
        "game", "save-order",
        "--system", "MAME",
        "--order-file", str(order_file),
        "--apply",
    ], catch_exceptions=False)
    assert result.exit_code == 0, result.output

    db = HyperspinDatabase("MAME", db_path)
    db.load()
    names = [g.name for g in db.iter_xml_order()]
    assert names[0] == "Contra", "listed game must come first"
    assert set(names) == {"1942", "Contra", "Zelda"}, "no games dropped"
