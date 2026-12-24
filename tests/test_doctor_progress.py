"""`doctor` opens every video on a cabinet, which takes minutes. It printed nothing
until the end, so the Run health check button looked like it had hung."""
import time

from click.testing import CliRunner

from spindoctor import health
from spindoctor.cli import cli
from spindoctor.config import Config


def _only_these_checks_do_anything(monkeypatch, **checks):
    for name in dir(health):
        if name.startswith("check_"):
            monkeypatch.setattr(health, name, checks.get(name, lambda *_a, **_k: health.Check(
                name="other", status=health.Status.OK)))


def _slow(*_args):
    time.sleep(0.4)
    return health.Check(name="Black videos", status=health.Status.OK, detail="read them all")


def test_a_slow_check_is_named_while_it_runs(monkeypatch):
    monkeypatch.setattr(health, "SLOW_CHECK_SECONDS", 0.1)
    _only_these_checks_do_anything(monkeypatch, check_black_videos=_slow)
    named = []
    report = health.run_health_checks(Config(), on_slow=named.append)
    assert named == ["Black videos"]
    assert "Black videos" in [c.name for c in report.checks]


def test_doctor_says_what_it_is_checking(monkeypatch, config_home):
    monkeypatch.setattr(health, "SLOW_CHECK_SECONDS", 0.1)
    _only_these_checks_do_anything(monkeypatch, check_black_videos=_slow)
    result = CliRunner().invoke(cli, ["doctor"])
    assert result.exit_code == 0, result.output
    assert "still checking: Black videos" in result.output
    assert result.output.index("still checking: Black videos") < result.output.index("SpinDoctor health")
    assert result.output.count("still checking") == 1
