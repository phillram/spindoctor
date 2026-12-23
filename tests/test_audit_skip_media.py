"""``audit --no-media`` and ``report --no-media`` don't call unchecked media missing,
and ``audit`` goes through the files once, not again for its automatic CSV."""
from __future__ import annotations

import csv

import pytest
from click.testing import CliRunner

import spindoctor.audit as audit_mod
from spindoctor.cli import cli
from spindoctor.config import MEDIA_TYPES, Config, save_config


@pytest.fixture
def run(isolated_config, tmp_path, monkeypatch):
    database = tmp_path / "hs" / "Databases" / "NES" / "NES.xml"
    database.parent.mkdir(parents=True)
    fields = "".join(f"<{f}>x</{f}>" for f in ("manufacturer", "year", "genre", "rating"))
    database.write_text(f'<menu><game name="Mario"><description>Mario</description>{fields}</game></menu>',
                        encoding="utf-8")
    (tmp_path / "roms" / "NES").mkdir(parents=True)
    (tmp_path / "roms" / "NES" / "Mario.nes").touch()
    save_config(Config(roms_dir=str(tmp_path / "roms"), hyperspin_dir=str(tmp_path / "hs"),
                       auto_audit_export_dir=str(tmp_path / "exports")))
    scans = []
    audit_system = audit_mod.audit_system
    monkeypatch.setattr(audit_mod, "audit_system",
                        lambda name, *a, **kw: scans.append(kw["check_media_flag"]) or audit_system(name, *a, **kw))

    def go(*args):
        scans.clear()
        result = CliRunner().invoke(cli, [*args, "--system", "NES"], catch_exceptions=False)
        assert result.exit_code == 0, result.output
        run_csv = sorted((tmp_path / "exports").glob("*.csv"))
        go.rows = list(csv.DictReader(run_csv[-1].open(encoding="utf-8", newline=""))) if run_csv else []
        return " ".join(result.output.split())

    go.scans = scans
    return go


def test_unchecked_media_are_not_missing(run):
    assert "Missing media: not checked" in run("audit", "--no-media")
    assert run.scans == [False]
    assert run.rows[0]["missing_media"] == "" and {run.rows[0][t] for t in MEDIA_TYPES} == {""}
    summary = run("report", "--no-media", "--format", "summary")
    assert summary.split("NES", 1)[1].split("│")[-3].strip() == "—"
    assert "No games need attention" in run("audit", "--no-media", "--detailed")


def test_checked_media_still_count_and_are_checked_once(run):
    assert "Missing media: 1" in run("audit")
    assert run.scans == [True]
    assert "wheel" in run.rows[0]["missing_media"] and run.rows[0]["wheel"] == "False"
