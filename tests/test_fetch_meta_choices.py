"""How ``fetch-meta`` and ``fetch-media`` decide which game a ROM is.

Saved decisions outrank new scores in every CLI selection mode.
"""
import csv
import json
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from spindoctor import matcher, scraper
from spindoctor.cli import cli
from spindoctor.config import load_config, save_config
from spindoctor.database import GameEntry, HyperspinDatabase, load_database
from spindoctor.scraper import GameMetadata
from tests.helpers import build_nes_library
from tests.test_fetch_media_needed_games import _fake_downloads, _remove_wheel


@pytest.mark.parametrize("score", [.5, .99])
@pytest.mark.parametrize("mode", ["--interactive", "--auto-best", "--skip-ambiguous"])
@pytest.mark.parametrize("choice", ["second", matcher.SKIP_SENTINEL])
def test_fetch_meta_respects_saved_choice_and_skip(
    isolated_config, tmp_path, monkeypatch, score, mode, choice,
):
    cfg = build_nes_library(tmp_path)
    monkeypatch.setattr(matcher, "CACHE_DIR", tmp_path / "decisions")
    candidates = [
        GameMetadata(name="First", source_id="first", year="2000", match_score=score),
        GameMetadata(name="Second", source_id="second", year="1999", match_score=.4),
    ]
    if choice == "second":
        choice = f"{candidates[1].source}:second"
    matcher.save_cache("nes", {"mario": choice})
    monkeypatch.setattr(scraper, "build_client", lambda *args, **kwargs: SimpleNamespace(
        fetch_with_search=lambda *args, **kwargs: candidates,
    ))
    monkeypatch.setattr(matcher, "_prompt", lambda *args: pytest.fail("saved choices must not prompt"))
    result = CliRunner().invoke(cli, ["fetch-meta", "--system", "nes", "--game", "mario",
                                     "--all-games", mode, "--apply"])
    assert result.exit_code == 0, result.output
    expected_year = "1985" if choice == matcher.SKIP_SENTINEL else "1999"
    assert load_database("nes", cfg.databases_dir).games()["mario"].year == expected_year


def test_missing_cached_candidate_is_unresolved():
    assert matcher.cached_match("game", [GameMetadata(name="New", source_id="new")],
                                {"game": "old"}) == (False, None)


def test_prompted_choice_keeps_provider_when_ids_collide(tmp_path, monkeypatch):
    monkeypatch.setattr(matcher, "CACHE_DIR", tmp_path)
    candidates = [
        GameMetadata(name="First", source="screenscraper", source_id="42"),
        GameMetadata(name="Second", source="thegamesdb", source_id="42"),
    ]
    monkeypatch.setattr("builtins.input", lambda *args: "2")
    assert matcher.choose_match("game", candidates, "nes") is candidates[1]
    monkeypatch.setattr("builtins.input", lambda *args: pytest.fail("saved choice must not prompt"))
    assert matcher.choose_match("game", candidates, "nes") is candidates[1]


def test_legacy_unqualified_choice_is_not_trusted_when_providers_collide():
    candidates = [
        GameMetadata(name="First", source="screenscraper", source_id="42"),
        GameMetadata(name="Second", source="thegamesdb", source_id="42"),
    ]
    assert matcher.cached_match("game", candidates, {"game": "42"}) == (False, None)


# ─── fetch-media decides the same way ─────────────────────────────────────────

def _wheel(name, score):
    return GameMetadata(name=name, source_id=name.lower(), match_score=score,
                        wheel_url=f"https://example.invalid/{name.lower()}.png")


def _fetch_wheel(monkeypatch, tmp_path, candidates, *options, answer=None):
    """Run ``fetch-media`` for mario's missing wheel. Returns the output, the
    URLs it downloads, and the candidates it asked the source to complete."""
    from spindoctor.media import MediaDownloader

    monkeypatch.setattr(matcher, "CACHE_DIR", tmp_path / "decisions")
    _remove_wheel(tmp_path, "mario")
    completed = []
    monkeypatch.setattr(scraper, "build_client", lambda *args, **kwargs: SimpleNamespace(
        fetch_with_search=lambda *args, **kwargs: candidates,
        load_media=lambda meta: completed.append(meta.name),
    ))
    _fake_downloads(monkeypatch, [])
    urls = []
    download_many = MediaDownloader.download_many

    def recording(self, jobs, *args, **kwargs):
        urls.extend(url for _game, _type, url in jobs)
        return download_many(self, jobs, *args, **kwargs)

    monkeypatch.setattr(MediaDownloader, "download_many", recording)
    result = CliRunner().invoke(cli, ["fetch-media", "--system", "nes", "--types", "wheel",
                                      *options, "--apply"], input=answer)
    assert result.exit_code == 0, result.output
    return result.output, urls, completed


@pytest.mark.parametrize("score", [.5, .99])
@pytest.mark.parametrize("mode", ["--interactive", "--auto-best", "--skip-ambiguous"])
@pytest.mark.parametrize("skipped", [False, True])
def test_fetch_media_respects_saved_choice_and_skip(
    isolated_config, tmp_path, monkeypatch, score, mode, skipped,
):
    build_nes_library(tmp_path)
    candidates = [_wheel("First", score), _wheel("Second", .4)]
    monkeypatch.setattr(matcher, "CACHE_DIR", tmp_path / "decisions")
    matcher.save_cache("nes", {"mario": matcher.SKIP_SENTINEL if skipped
                               else f"{candidates[1].source}:second"})
    monkeypatch.setattr(matcher, "_prompt", lambda *args: pytest.fail("saved choices must not prompt"))

    _out, urls, _completed = _fetch_wheel(monkeypatch, tmp_path, candidates, mode)

    assert urls == ([] if skipped else ["https://example.invalid/second.png"])


@pytest.mark.parametrize("mode, answer, downloaded", [
    ("--skip-ambiguous", None, None),
    ("--interactive", "0\n", None),
    ("--interactive", "2\n", "second"),
    ("--auto-best", None, "first"),
])
def test_fetch_media_settles_an_unsure_match_as_asked(
    isolated_config, tmp_path, monkeypatch, mode, answer, downloaded,
):
    build_nes_library(tmp_path)
    report = tmp_path / "report.csv"

    out, urls, completed = _fetch_wheel(
        monkeypatch, tmp_path, [_wheel("First", .6), _wheel("Second", .5)],
        mode, "--report", str(report), answer=answer)

    assert urls == ([f"https://example.invalid/{downloaded}.png"] if downloaded else [])
    # A search result other than the best one comes without its media.
    assert completed == (["Second"] if downloaded == "second" else [])
    assert "First" in out and "60%" in out
    with open(report, newline="", encoding="utf-8") as f:
        mario = next(r for r in csv.DictReader(f) if r["rom_name"] == "mario")
    assert mario["wheel_result"] == ("downloaded" if downloaded else "ambiguous")


@pytest.mark.parametrize("configured, options, accepted", [
    (.8, [], True),
    (.95, [], False),
    (.95, ["--threshold", "0.8"], True),
])
def test_fetch_media_uses_the_match_threshold(
    isolated_config, tmp_path, monkeypatch, configured, options, accepted,
):
    cfg = build_nes_library(tmp_path)
    cfg.match_threshold = configured
    save_config(cfg)

    _out, urls, _completed = _fetch_wheel(monkeypatch, tmp_path, [_wheel("First", .9)],
                                          "--skip-ambiguous", *options)

    assert bool(urls) is accepted


@pytest.mark.parametrize("description, by_file_name, accepted", [
    ("sf2", False, False), ("Street Fighter II", False, True), ("sf2", True, True)])
@pytest.mark.parametrize("command", ["fetch-meta", "fetch-media"])
def test_auto_best_leaves_out_a_match_that_is_nothing_like_the_game(
    isolated_config, tmp_path, monkeypatch, command, description, by_file_name, accepted,
):
    """Any best match was taken, also one of 0%. A MAME name looks like no
    title, so the game's own title in the database counts too, and a hit for
    the ROM's file name is the game, whatever a text search found."""
    cfg = build_nes_library(tmp_path)
    monkeypatch.setattr(matcher, "CACHE_DIR", tmp_path / "decisions")
    db = load_database("nes", cfg.databases_dir)
    db.upsert_game(GameEntry(name="sf2", description=description))
    db.save()
    best = GameMetadata(name="Street Fighter II: The World Warrior", source_id="1", match_score=.11,
                        genre="Fighting", wheel_url="https://example.invalid/sf2.png", by_file_name=by_file_name)
    found = [GameMetadata(name="SF2000", source_id="2", match_score=.3), best] if by_file_name else [best]
    monkeypatch.setattr(scraper, "build_client", lambda *args, **kwargs: SimpleNamespace(
        fetch_with_search=lambda *args, **kwargs: found))
    queued = []
    _fake_downloads(monkeypatch, queued)

    result = CliRunner().invoke(cli, [command, "--system", "nes", "--game", "sf2", "--auto-best", "--apply"]
                                + (["--types", "wheel"] if command == "fetch-media" else []))

    assert result.exit_code == 0, result.output
    if command == "fetch-meta":
        changed = load_database("nes", cfg.databases_dir).games()["sf2"].genre == "Fighting"
    else:
        changed = ("sf2", "wheel") in queued
    assert changed is accepted
    assert ("are left out" in result.output) is not accepted
    how = ", found by its file name" if by_file_name else ""
    assert f"sf2 → Street Fighter II: The World Warrior (11%{how})" in " ".join(result.output.split())


def test_a_lone_unsure_match_is_asked_about(tmp_path, monkeypatch):
    monkeypatch.setattr(matcher, "CACHE_DIR", tmp_path)
    only = GameMetadata(name="Something else", source_id="1", match_score=.3)
    monkeypatch.setattr("builtins.input", lambda *args: "0")
    assert matcher.choose_match("game", [only], "nes") is None
    assert matcher.choose_match("other game", [only], "nes", interactive=False) is only


# ─── what a run says and writes ───────────────────────────────────────────────

def _found(monkeypatch, **fields):
    monkeypatch.setattr(scraper, "build_client", lambda *args, **kwargs: SimpleNamespace(
        fetch_with_search=lambda name, *args, **kwargs: [
            GameMetadata(name=name, source_id="1", match_score=1.0, **fields)],
    ))


@pytest.mark.parametrize("apply_changes", [False, True])
def test_fetch_meta_lists_the_values_it_replaces(isolated_config, tmp_path, monkeypatch, apply_changes):
    cfg = build_nes_library(tmp_path)
    _found(monkeypatch, year="1999", genre="Platformer", rating="4")

    result = CliRunner().invoke(cli, ["fetch-meta", "--system", "nes", "--game", "mario",
                                      "--all-games", "--auto-best"]
                                + (["--apply"] if apply_changes else []))

    assert result.exit_code == 0, result.output
    verb = "replaced" if apply_changes else "would replace"
    assert f"{verb} year: 1985 → 1999" in result.output
    # The same genre again, and a rating that was empty, aren't replacements.
    assert "genre:" not in result.output and "rating:" not in result.output
    mario = load_database("nes", cfg.databases_dir).games()["mario"]
    assert (mario.year, mario.rating) == (("1999", "4") if apply_changes else ("1985", ""))


def test_fetch_meta_fills_only_the_empty_fields(isolated_config, tmp_path, monkeypatch):
    """One empty field was enough to replace every other value of a game."""
    cfg = build_nes_library(tmp_path)
    db = load_database("nes", cfg.databases_dir)
    db.upsert_game(GameEntry(name="mine", description="Mine", year="1985", manufacturer="Me"))
    db.save()
    _found(monkeypatch, year="1999", genre="Platformer", manufacturer="Other")
    args = ["fetch-meta", "--system", "nes", "--auto-best", "--apply"]

    preview = CliRunner().invoke(cli, [*args[:-1], "--game", "mine"])
    assert "→ 'mine' (genre Platformer)" in preview.output      # not what the source has for the others
    result = CliRunner().invoke(cli, [*args, "--game", "mine"])

    assert result.exit_code == 0 and "replaced" not in result.output, result.output
    mine = load_database("nes", cfg.databases_dir).games()["mine"]
    assert (mine.year, mine.manufacturer, mine.genre) == ("1985", "Me", "Platformer")

    result = CliRunner().invoke(cli, [*args, "--game", "mine"])     # complete by now
    assert result.exit_code == 0 and "add --all-games" in result.output
    assert load_database("nes", cfg.databases_dir).games()["mine"].year == "1985"


@pytest.mark.parametrize("command", [
    ["fetch-meta", "--system", "nes", "--all-games", "--auto-best"],
    ["update-db", "--system", "nes"],
])
def test_only_an_applied_run_writes_the_auto_audit(isolated_config, tmp_path, monkeypatch, command):
    cfg = build_nes_library(tmp_path)
    exports = tmp_path / "exports"
    cfg.auto_audit_export_dir = str(exports)
    save_config(cfg)
    _found(monkeypatch, year="1999")

    assert CliRunner().invoke(cli, command).exit_code == 0
    assert not exports.exists()

    assert CliRunner().invoke(cli, [*command, "--apply"]).exit_code == 0
    assert len(list(exports.glob("audit_*.csv"))) == 1


def _add_system_with_mario(tmp_path, system):
    (tmp_path / "roms" / system).mkdir()
    (tmp_path / "roms" / system / "mario.nes").write_text("rom", encoding="utf-8")
    folder = tmp_path / "hs" / "Databases" / system
    folder.mkdir()
    db = HyperspinDatabase(system, folder / f"{system}.xml")
    db.upsert_game(GameEntry(name="mario", description="Mario"))
    db.save()


def test_fetch_media_report_keeps_same_named_games_apart(isolated_config, tmp_path, monkeypatch):
    """mario is in both systems; the source has only the nes one."""
    build_nes_library(tmp_path)
    _remove_wheel(tmp_path, "mario")
    _add_system_with_mario(tmp_path, "snes")
    monkeypatch.setattr(scraper, "build_client", lambda *args, **kwargs: SimpleNamespace(
        fetch_with_search=lambda name, system, **kwargs: (
            [_wheel("Mario", 1.0)] if system == "nes" else []),
    ))
    _fake_downloads(monkeypatch, [])
    report = tmp_path / "report.csv"

    result = CliRunner().invoke(cli, ["fetch-media", "--all", "--types", "wheel", "--apply",
                                      "--report", str(report)])

    assert result.exit_code == 0, result.output
    with open(report, newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    wheel = rows[0].index("wheel_result")
    audited = {(r[0], r[1]): r[wheel] for r in rows[1:] if len(r) == len(rows[0])}
    assert audited[("nes", "mario")] == "downloaded"
    assert audited[("snes", "mario")] == "no_match"
    footer = rows[rows.index(["Games with missing media this run"]) + 2:]
    assert footer == [["snes", "mario", "wheel"]]
    assert "[snes] mario: wheel" in result.output
    assert "[nes] mario" not in result.output


def test_fetch_meta_names_every_system_a_game_wasnt_found_for(isolated_config, tmp_path, monkeypatch):
    build_nes_library(tmp_path)
    _add_system_with_mario(tmp_path, "snes")
    monkeypatch.setattr(scraper, "build_client", lambda *args, **kwargs: SimpleNamespace(
        fetch_with_search=lambda *args, **kwargs: []))

    result = CliRunner().invoke(cli, ["fetch-meta", "--all", "--all-games"])

    assert result.exit_code == 0, result.output
    assert "[nes] mario" in result.output and "[snes] mario" in result.output


@pytest.mark.parametrize("command", [
    ["fetch-meta", "--system", "nes", "--all-games"],
    ["fetch-media", "--system", "nes", "--types", "wheel", "--overwrite"],
])
def test_a_source_that_fails_is_shown_while_another_answers(
    isolated_config, tmp_path, monkeypatch, command,
):
    build_nes_library(tmp_path)
    monkeypatch.setattr(scraper, "build_client", lambda *args, **kwargs: SimpleNamespace(
        fetch_with_search=lambda *args, **kwargs: [_wheel("Mario", 1.0)],
        source_errors=("ScreenScraper: HTTP 430 (quota)",),
    ))

    result = CliRunner().invoke(cli, command)

    assert result.exit_code == 0, result.output
    out = " ".join(result.output.split())
    assert out.count("HTTP 430 (quota)") == 1       # not once per game
    assert "ScreenScraper failed for 3 game(s)" in out


def _failing_source(monkeypatch, *errors):
    """A source whose answers are *errors* in turn, then the last one again; None is "no such game"."""
    asked = []

    def look_up(name, _system, **_kw):
        asked.append(name)
        error = errors[min(len(asked), len(errors)) - 1]
        if error:
            raise scraper.MetadataError(error)
        return []

    monkeypatch.setattr(scraper, "build_client",
                        lambda *_a, **_kw: SimpleNamespace(source_name="thegamesdb", fetch_with_search=look_up))
    return asked


_REFUSED = "TheGamesDB fetch failed: 403 Client Error (HTTP 403, raw: [invalid] key)"
_OFFLINE = "TheGamesDB fetch failed: Connection refused"


@pytest.mark.parametrize("errors, tries", [
    ([_REFUSED], 1),
    ([_OFFLINE], 3),
    ([_OFFLINE, _OFFLINE, None, _OFFLINE], 6),      # an answer in between starts the count again
])
@pytest.mark.parametrize("command", [
    ["fetch-meta", "--all-games"], ["fetch-media", "--types", "wheel", "--overwrite"]])
def test_a_run_stops_when_every_lookup_would_fail(
    isolated_config, tmp_path, monkeypatch, command, errors, tries,
):
    build_nes_library(tmp_path)
    for system in ("genesis", "snes", "turbo", "zx"):
        _add_system_with_mario(tmp_path, system)
    asked = _failing_source(monkeypatch, *errors)

    result = CliRunner().invoke(cli, [*command, "--all"])

    out = " ".join(result.output.split())
    assert result.exit_code == 1, result.output
    assert len(asked) == tries
    assert "Stopped looking up games" in out
    assert "Systems not looked up" in out and "zx: 1 game(s)" in out
    assert "ambiguous" not in out
    if errors == [_REFUSED]:
        assert "[invalid] key" in out           # not taken for markup


@pytest.mark.parametrize("command", [
    ["fetch-meta", "--all-games"], ["fetch-media", "--types", "wheel", "--overwrite"],
    ["fetch-media", "--types", "wheel", "--overwrite", "--apply"]])
def test_games_the_run_stopped_before_are_named(isolated_config, tmp_path, monkeypatch, command):
    build_nes_library(tmp_path)
    asked = _failing_source(monkeypatch, _REFUSED)

    result = CliRunner().invoke(cli, [*command, "--system", "nes"])

    missed = {"mario", "zelda", "contra"} - set(asked)
    assert len(missed) == 2
    for game in missed:
        at = result.output.index(game)
        assert "not looked up, as the run stopped" in result.output[at:at + 120]


@pytest.mark.parametrize("command", [["fetch-meta"], ["fetch-media"]])
@pytest.mark.parametrize("system, code, says", [
    ("Nintendo 46", 1, "There is no system named Nintendo 46. Did you mean Nintendo 64?"),
    ("Nintendo 64", 0, "No games in its database yet"),
])
def test_a_system_without_games_isnt_complete(
    isolated_config, tmp_path, monkeypatch, command, system, code, says,
):
    build_nes_library(tmp_path)
    (tmp_path / "roms" / "Nintendo 64").mkdir()
    _failing_source(monkeypatch, None)

    result = CliRunner().invoke(cli, [*command, "--system", system])

    assert result.exit_code == code, result.output
    assert says in " ".join(result.output.split())
    assert "complete" not in result.output


def test_an_error_names_the_game_whatever_its_name(isolated_config, tmp_path, monkeypatch):
    cfg = build_nes_library(tmp_path)
    db = load_database("nes", cfg.databases_dir)
    db.upsert_game(GameEntry(name="Kirby [b]", description="Kirby"))
    db.save()
    _failing_source(monkeypatch, "TheGamesDB returned something odd")

    result = CliRunner().invoke(cli, ["fetch-meta", "--system", "nes", "--game", "Kirby [b]"])

    assert "Error for Kirby [b]: TheGamesDB returned something odd" in result.output


def test_a_run_says_which_source_it_asks(isolated_config, tmp_path, monkeypatch):
    cfg = build_nes_library(tmp_path)
    cfg.thegamesdb_key = "k"
    save_config(cfg)
    monkeypatch.setattr(scraper.TheGamesDBClient, "fetch_with_search", lambda *_a, **_kw: [])

    result = CliRunner().invoke(cli, ["fetch-meta", "--system", "nes", "--source", "both", "--all-games"])

    assert result.exit_code == 0, result.output
    assert "Source: TheGamesDB" in result.output


@pytest.mark.parametrize("command", [["fetch-meta", "--all-games"], ["fetch-media", "--overwrite", "--types", "wheel"]])
def test_games_without_a_sure_match_are_listed_with_their_ids(isolated_config, tmp_path, monkeypatch, command):
    build_nes_library(tmp_path)
    monkeypatch.setattr(scraper, "build_client", lambda *_a, **_kw: SimpleNamespace(
        fetch_with_search=lambda *_a, **_k: [
            GameMetadata(name="Mario Bros. 3", source="screenscraper", source_id="1234", year="1988", match_score=.7),
            GameMetadata(name="Marion", source="launchbox", source_id="5", match_score=.6)]))

    result = CliRunner().invoke(cli, [*command, "--system", "nes", "--game", "mario", "--skip-ambiguous"])

    out = " ".join(result.output.split())
    assert "mario Mario Bros. 3 (1988), 70%, ScreenScraper ID 1234 Marion, 60%, LaunchBox" in out
    assert "match set" in out and "Fix one game on Metadata & Media" in out


# ─── picking the match by hand ────────────────────────────────────────────────

def _match(*args, code=0):
    result = CliRunner().invoke(cli, ["match", *args])
    assert result.exit_code == code, result.output
    return result


def test_a_match_picked_by_hand_is_the_one_the_next_run_uses(isolated_config, tmp_path, monkeypatch):
    """A run that was unsure could only be settled by looking up an ID yourself."""
    monkeypatch.setattr(matcher, "CACHE_DIR", tmp_path / "decisions")
    cfg = build_nes_library(tmp_path)
    sure = GameMetadata(name="Mario Two", source="screenscraper", source_id="1", year="2001", match_score=.97)
    right = GameMetadata(name="Mario One", source="launchbox", source_id="7", year="1999", match_score=.5)
    monkeypatch.setattr(scraper, "build_client", lambda *args, **kwargs: SimpleNamespace(
        fetch_with_search=lambda *args, **kwargs: [sure, right], search=lambda *args: [right]))
    game = ("--system", "nes", "--game", "mario")
    found = json.loads(_match("candidates", *game, "--json").stdout)["games"]
    assert [(g["choice"], g["name"]) for g in found] == [
        ("screenscraper:1", "Mario Two"), ("launchbox:7", "Mario One")]

    _match("set", *game, "launchbox:7")
    fetch = ["fetch-meta", *game, "--all-games", "--skip-ambiguous", "--apply"]
    CliRunner().invoke(cli, fetch)
    assert load_database("nes", cfg.databases_dir).games()["mario"].year == "1999"

    # An ID every source is asked for; it takes the choice's place, and a skip takes its.
    _match("set", *game, "screenscraper:1")
    assert load_config().game_overrides == {"nes": {"mario": {"screenscraper_id": 1}}}
    assert not json.loads(_match("list", "--json").stdout).get("nes")
    _match("set", *game, "skip")
    assert load_config().game_overrides == {}
    assert json.loads(_match("list", "--system", "nes", "--json").stdout) == {"nes": {"mario": "skip"}}


def test_one_saved_choice_can_be_cleared(isolated_config, tmp_path, monkeypatch):
    monkeypatch.setattr(matcher, "CACHE_DIR", tmp_path / "decisions")
    matcher.save_cache("nes", {"mario": "launchbox:7", "zelda": matcher.SKIP_SENTINEL})
    _match("clear", "--system", "nes", "--game", "mario", "--yes")
    assert matcher.load_cache("nes") == {"zelda": matcher.SKIP_SENTINEL}


@pytest.mark.parametrize("choice", ["5775", "screenscraper:", "screenscraper:five", "nowhere:5"])
def test_a_match_that_isnt_one_is_turned_down(isolated_config, tmp_path, monkeypatch, choice):
    monkeypatch.setattr(matcher, "CACHE_DIR", tmp_path / "decisions")
    build_nes_library(tmp_path)
    assert "match candidates" in _match("set", "--system", "nes", "--game", "mario", choice, code=2).output
    assert not matcher.load_cache("nes") and load_config().game_overrides == {}
