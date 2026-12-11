import json
from threading import Event
from unittest.mock import MagicMock

import pytest
import urllib3
from click.testing import CliRunner

from gformbot import cli, updates
from gformbot.updates import _latest_release


@pytest.mark.parametrize(
    ("version", "yanked", "expected"),
    [
        ("0.4.10", False, "0.4.10"),
        ("0.4.7", False, None),
        ("0.4.6", False, None),
        ("0.5.0rc1", False, None),
        ("0.5.0", True, None),
        ("0.5.0\nExtra text", False, None),
    ],
)
def test_update_requires_a_newer_available_stable_release(monkeypatch, version, yanked, expected):
    monkeypatch.setattr(updates, "__version__", "0.4.7")
    http = MagicMock()
    pool = http.return_value.__enter__.return_value
    response = pool.request.return_value.__enter__.return_value
    response.status = 200
    response.read.return_value = json.dumps(
        {"info": {"version": version}, "urls": [{"yanked": yanked}]}
    ).encode()
    monkeypatch.setattr(urllib3, "PoolManager", http)

    assert _latest_release() == expected
    args, options = pool.request.call_args
    assert args == ("GET", "https://pypi.org/pypi/gformbot/json")
    assert options["retries"] is False and options["redirect"] is False


def test_update_failure_is_silent(monkeypatch):
    pool = MagicMock()
    pool.return_value.__enter__.return_value.request.side_effect = urllib3.exceptions.ReadTimeoutError(
        None, "", "Timed out"
    )
    monkeypatch.setattr(urllib3, "PoolManager", pool)
    assert _latest_release() is None


def test_update_result_is_pending_while_network_is_busy(monkeypatch):
    entered, release = Event(), Event()

    def fetch():
        entered.set()
        release.wait(5)
        return "0.4.8"

    monkeypatch.setattr(updates, "_latest_release", fetch)
    result = updates.start_check()
    try:
        assert entered.wait(5)
        assert not result.done()
    finally:
        release.set()
    assert result.result(timeout=5) == "0.4.8"


def test_only_interactive_launch_starts_update_check(monkeypatch):
    launched = []
    monkeypatch.setattr(updates, "start_check", lambda: launched.append("check"))
    monkeypatch.setattr(cli, "_wizard", lambda: launched.append("menu"))
    runner = CliRunner()
    monkeypatch.setattr(cli, "_INQUIRER", False)
    assert runner.invoke(cli.cli).exit_code == 0
    assert launched == ["menu"]
    launched.clear()
    monkeypatch.setattr(cli, "_INQUIRER", True)
    for args in (["--help"], ["--version"], ["log"]):
        assert runner.invoke(cli.cli, args).exit_code == 0
    assert not launched
    assert runner.invoke(cli.cli).exit_code == 0
    assert launched == ["check", "menu"]


def test_upgrade_command_uses_pipx_for_pipx_environment(monkeypatch, tmp_path):
    monkeypatch.setattr(updates.sys, "prefix", str(tmp_path))
    monkeypatch.setattr(updates.sys, "platform", "win32")
    assert updates.upgrade_command() == "py -m pip install --upgrade gformbot"
    (tmp_path / "pipx_metadata.json").touch()
    assert updates.upgrade_command() == "pipx upgrade gformbot"
