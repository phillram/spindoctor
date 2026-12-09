"""The diff CLI must inspect the selected backup, not its former location."""
import json

import pytest
from click.testing import CliRunner

from spindoctor.cli import cli
from tests.helpers import write_bytes


@pytest.mark.parametrize("original_present", [False, True])
def test_diff_uses_relocated_snapshot(tmp_path, original_present):
    live = tmp_path / "live"
    live.mkdir()
    original = tmp_path / "original" / "Games"
    if original_present:
        original.mkdir(parents=True)
    selected = tmp_path / "selected"
    write_bytes(selected / "Games" / "only-in-selected.zip", b"saved")
    (selected / "manifest.json").write_text(json.dumps({
        "version": 1,
        "items": [{"component": "roms", "src": str(live), "dest": str(original)}],
    }), encoding="utf-8")

    result = CliRunner().invoke(cli, ["diff", str(selected)])
    assert result.exit_code == 0, result.output
    assert "only-in-selected.zip" in result.output
    assert "Backup path not found" not in result.output
    assert "No differences found" not in result.output


@pytest.mark.parametrize("missing", ["live", "snapshot"])
def test_diff_does_not_report_clean_when_comparison_is_skipped(tmp_path, missing):
    live = tmp_path / "live"
    selected = tmp_path / "selected"
    selected.mkdir()
    if missing != "live":
        live.mkdir()
    if missing != "snapshot":
        (selected / "Games").mkdir()
    (selected / "manifest.json").write_text(json.dumps({
        "version": 1,
        "items": [{
            "component": "roms", "src": str(live), "dest": str(selected / "Games"),
        }],
    }), encoding="utf-8")

    result = CliRunner().invoke(cli, ["diff", str(selected)])
    assert "No differences found" not in result.output
    assert "incomplete" in result.output.lower()
