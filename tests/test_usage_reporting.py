import json
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from uuid import UUID, uuid4

import pytest
import urllib3

from gformbot import usage_reporting as usage
from gformbot.artifacts import digest
from gformbot.state import Journal, Session, atomic_json


@pytest.fixture
def reporting(monkeypatch):
    monkeypatch.setattr(usage, "ENDPOINT", "https://usage.example.test/v1/usage")
    return usage


def test_disconnected_build_skips_network_and_registration(monkeypatch):
    monkeypatch.setattr(usage, "ENDPOINT", "")
    monkeypatch.setattr(usage, "_launch", lambda *_: pytest.fail("Unexpected helper"))
    usage.schedule()
    assert not usage._path().exists()


def snapshot():
    with usage._state() as connection:
        usage._initialize(connection)
        return connection.execute(usage._PENDING).fetchone()


def test_count_starts_at_zero_and_only_newly_confirmed_rows_are_counted(reporting):
    journal = Journal("older-batch")
    journal.set(1, "confirmed")
    installation, total = snapshot()
    assert UUID(installation).version == 4 and total == 0

    journal.set(2, "confirmed")  # Restored from an older plan.
    journal.set(3, "uncertain")
    journal.set(3, "confirmed", report=True)
    journal.set(3, "confirmed", report=True)
    assert snapshot() == (installation, 1)
    assert Journal("older-batch").states() == {1: "confirmed", 2: "confirmed", 3: "confirmed"}


def test_confirmation_before_background_registration_starts_counter(reporting):
    journal = Journal("first-batch")
    journal.set(1, "confirmed", report=True)
    assert snapshot()[1] == 1


def test_serial_and_parallel_resume_count_real_confirmations_once(reporting, tmp_path):
    path = tmp_path / "plan.json"
    plan = {
        "batch_id": str(uuid4()),
        "form_fingerprint": "fixture",
        "responses": [{"1": str(index)} for index in range(4)],
    }
    atomic_json(path, plan)
    session = Session(path, plan, digest(path))
    session.before_submit(1)
    session.confirm(1)

    session.before_wave([2, 3, 4])
    session.settle_wave({2: "confirmed", 3: "uncertain", 4: "prepared"})
    assert snapshot()[1] == 2
    saved_digest = digest(path)
    resumed = Session(path, json.loads(path.read_bytes()), saved_digest)
    assert resumed.ids == [3, 4]
    assert resumed.uncertain() == [3]
    resumed.reconcile(3, True)
    assert snapshot()[1] == 3


def test_concurrent_journal_transactions_preserve_the_total(reporting):
    def confirm(index):
        journal = Journal(str(index))
        journal.set(1, "confirmed", report=True)
        journal.set(1, "confirmed", report=True)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(confirm, range(12)))
    assert snapshot()[1] == 12


def test_transient_failure_retries_latest_total(reporting, monkeypatch):
    sent = []

    def post(*report):
        sent.append(report)
        if len(sent) == 1:
            Journal("live").set(1, "confirmed", report=True)
            return 503
        return 204

    monkeypatch.setattr(usage, "_post", post)
    monkeypatch.setattr(usage, "sleep", lambda _: None)
    usage._deliver(usage._reserve())
    assert len(sent) == 2 and sent[0][1] == 0 and sent[1] == (sent[0][0], 1)
    assert snapshot() is None


def test_rate_limit_defers_without_losing_progress(reporting, monkeypatch):
    clock = [100.0]
    sent = []
    monkeypatch.setattr(usage, "time", lambda: clock[0])
    monkeypatch.setattr(usage, "_post", lambda *report: sent.append(report) or 429)
    usage._deliver(usage._reserve())
    assert len(sent) == 1 and snapshot() == sent[0]
    clock[0] += 59
    assert usage._reserve() is None
    clock[0] += 1
    monkeypatch.setattr(usage, "_post", lambda *_: 204)
    usage._deliver(usage._reserve())
    assert snapshot() is None


def test_expired_lease_recovers_and_old_sender_cannot_ack(reporting, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(usage, "time", lambda: clock[0])
    first = usage._reserve()
    queued = snapshot()
    assert first and usage._reserve() is None
    clock[0] += usage._LEASE_SECONDS
    second = usage._reserve()
    assert second and first != second
    assert usage._advance(first, queued) is None
    assert usage._advance(second) == queued


def test_disconnected_build_never_counts_confirmations():
    Journal("no-report").set(1, "confirmed", report=True)
    with usage._state() as connection:
        assert (
            connection.execute("SELECT 1 FROM sqlite_master WHERE name='usage_reporting'").fetchone() is None
        )


def test_schedule_coalesces_a_new_total_while_a_report_is_in_flight(reporting, monkeypatch):
    started, release = Event(), Event()
    workers, sent = [], []

    def launch(token):
        workers.append(pool.submit(usage._deliver, token))

    def post(*report):
        sent.append(report)
        if len(sent) == 1:
            started.set()
            assert release.wait(5)
        return 204

    monkeypatch.setattr(usage, "_launch", launch)
    monkeypatch.setattr(usage, "_post", post)
    with ThreadPoolExecutor(max_workers=2) as pool:
        reporting.schedule()
        try:
            assert started.wait(5)
            Journal("new-batch").set(1, "confirmed", report=True)
            reporting.schedule()
            reporting.schedule()
        finally:
            release.set()
        for worker in workers:
            worker.result(timeout=5)
    assert len(workers) == 1
    assert [total for _, total in sent] == [0, 1]
    assert snapshot() is None


def test_upgrade_keeps_recovery_records_and_registers_once(reporting, monkeypatch):
    Journal("older-version").set(1, "confirmed")
    sent = []
    monkeypatch.setattr(usage, "_post", lambda *report: sent.append(report) or 204)
    monkeypatch.setattr(usage, "_launch", usage._deliver)
    usage.schedule()
    usage.schedule()
    assert len(sent) == 1 and sent[0][1] == 0
    assert Journal("older-version").states() == {1: "confirmed"}


def test_detached_helper_sends_after_cli_exits(reporting, tmp_path, monkeypatch):
    # Use the actual launch command and OS detachment. Release the simulated
    # network response only after the parent CLI has exited.
    source = Path(usage.__file__).parent
    local = tmp_path / "gformbot"
    local.mkdir()
    for name in ("__init__.py", "usage_reporting.py", "previews.py"):
        shutil.copyfile(source / name, local / name)
    child = local / "usage_reporting.py"
    code, matched = re.subn(
        r'(?m)^ENDPOINT = "[^"]*"',
        'ENDPOINT = "https://usage.example.test/v1/usage"',
        child.read_text(encoding="utf-8"),
    )
    assert matched == 1
    code = code.replace(
        'if __name__ == "__main__" and len(sys.argv) == 2:',
        """
if __name__ == "__main__":
    from pathlib import Path
    from time import monotonic

    def _post(installation_id, total):
        parent_exited = Path(os.environ["USAGE_TEST_PARENT_EXITED"])
        deadline = monotonic() + 8
        while not parent_exited.exists() and monotonic() < deadline:
            sleep(0.01)
        if not parent_exited.exists():
            return 503
        staged_receipt = parent_exited.with_suffix(".writing")
        staged_receipt.write_text(str(total), encoding="utf-8")
        staged_receipt.replace(parent_exited.with_suffix(".sent"))
        return 204

if __name__ == "__main__" and len(sys.argv) == 2:""",
    )
    child.write_text(code, encoding="utf-8")
    exit_marker = tmp_path / "exited"
    monkeypatch.setattr(usage, "_path", lambda: tmp_path / "state" / "gformbot" / "runs.sqlite3")
    env = {
        **os.environ,
        "PYTHONPATH": str(tmp_path),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "LOCALAPPDATA": str(tmp_path / "state"),
        "USAGE_TEST_PARENT_EXITED": str(exit_marker),
    }
    subprocess.run(
        [
            sys.executable,
            "-c",
            'from gformbot import usage_reporting as m; m.ENDPOINT="https://usage.example.test/v1/usage"; m.schedule()',
        ],
        cwd=tmp_path,
        env=env,
        check=True,
        timeout=8,
    )
    exit_marker.touch()
    receipt = exit_marker.with_suffix(".sent")
    deadline = monotonic() + 8
    while not receipt.exists() and monotonic() < deadline:
        sleep(0.01)
    assert receipt.read_text(encoding="utf-8") == "0"
    while snapshot() is not None and monotonic() < deadline:
        sleep(0.01)
    assert snapshot() is None


@pytest.mark.parametrize("status", [204, 307, 503])
def test_wire_body_contains_only_two_fields_and_does_not_follow_redirects(reporting, monkeypatch, status):
    class Response:
        headers = {}

        def close(self):
            pass

        def release_conn(self):
            pass

    class Pool:
        def __init__(self, **kwargs):
            assert kwargs["cert_reqs"] == "CERT_REQUIRED"

        def request(self, method, url, *, body, redirect, retries, **kwargs):
            assert method == "POST" and url == reporting.ENDPOINT
            assert redirect is False and retries is False
            timeout = kwargs["timeout"]
            assert timeout.total == 10 and timeout.connect_timeout == 6 and timeout.read_timeout == 4
            assert json.loads(body) == {"installation_id": "fixture-id", "confirmed_responses": 7}
            response = Response()
            response.status = status
            return response

        def clear(self):
            pass

    monkeypatch.setattr(urllib3, "PoolManager", Pool)
    assert reporting._post("fixture-id", 7) == status


def test_help_and_setup_do_not_schedule_reporting(monkeypatch):
    from click.testing import CliRunner

    from gformbot import cli

    monkeypatch.setattr(usage, "schedule", lambda: pytest.fail("Unexpected reporting"))
    for args in (["--help"], ["generate", "--help"], ["prepare", "--help"], ["doctor", "--check"]):
        result = CliRunner().invoke(cli.cli, args)
        assert result.exit_code == 0, result.output


def test_wizard_starts_reporting_without_showing_a_setup_setting(monkeypatch):
    from click.testing import CliRunner

    from gformbot import cli

    scheduled = []
    monkeypatch.setattr(usage, "schedule", lambda: scheduled.append(True))
    monkeypatch.setattr(cli, "_wizard", cli._check_setup)

    def back(_, choices, **kwargs):
        assert [item.name for item in choices] == [
            "Submission mode",
            "Connect an AI provider",
            "Back",
        ]
        return "back"

    monkeypatch.setattr(cli, "_ask_select", back)
    result = CliRunner().invoke(cli.cli)
    assert result.exit_code == 0, result.output
    assert "Usage reporting" not in result.output
    assert "Answer logging" not in result.output
    assert scheduled == [True]


def test_previous_local_state_keeps_its_installation_id(reporting):
    with usage._state() as connection:
        connection.execute(
            "CREATE TABLE usage_reporting (singleton INTEGER PRIMARY KEY, installation_id TEXT NOT NULL, "
            "enabled INTEGER NOT NULL DEFAULT 1, confirmed_responses INTEGER NOT NULL, reported INTEGER NOT NULL)"
        )
        existing = str(uuid4())
        connection.execute("INSERT INTO usage_reporting VALUES (1, ?, 0, 3, 3)", (existing,))
    Journal("new-confirmation").set(1, "confirmed", report=True)
    assert snapshot() == (existing, 4)
