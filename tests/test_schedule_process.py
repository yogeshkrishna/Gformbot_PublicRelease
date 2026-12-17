"""Exercise the actual detached queue without sending network requests."""

import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from time import monotonic, sleep

import gformbot


def test_schedule_worker_survives_cli_exit(tmp_path):
    # sitecustomize applies to both processes. Only the form transport is stubbed.
    (tmp_path / "sitecustomize.py").write_text(
        """
from gformbot import transport, usage_reporting

usage_reporting.ENDPOINT = ""

class Client:
    def __init__(self, config, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def submit(self, answer, *, before_submit, observe):
        before_submit()
        assert answer == {1: "A"}
        return True, "test confirmation received"

transport.Client = Client
""",
        encoding="utf-8",
    )
    state = tmp_path / "isolated state"
    package_root = Path(gformbot.__file__).resolve().parents[1]
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(map(str, (tmp_path, package_root))),
        "LOCALAPPDATA": str(state),
        "XDG_STATE_HOME": str(state),
    }
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
from time import time
from gformbot import cli, scheduled, transport
from gformbot.config import QuestionConfig, RunConfig
from gformbot.schedule_window import Window
from gformbot.state import Session

assert transport.Client.__module__ == "sitecustomize"
config = RunConfig(
    "https://docs.google.com/forms/d/e/test/viewform",
    questions=[QuestionConfig(1, "Choice", "radio", True, ["A", "B"], entry_id="entry.1")],
)
path = cli._save_plan(config, [{1: "A"}])
with Session.open_for_submission(path, config._plan_digest) as session:
    now = time()
    scheduled.enqueue(session, config, Window(now + 2, now + 6))
assert scheduled.ensure_worker()
""",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        check=True,
        timeout=12,
    )
    db = state / "gformbot" / "runs.sqlite3"
    deadline = monotonic() + 15
    while monotonic() < deadline:
        with sqlite3.connect(db) as connection:
            pending = connection.execute("SELECT count(*) FROM scheduled").fetchone()
            if pending == (0,):
                assert connection.execute("SELECT response, state FROM responses").fetchall() == [
                    (1, "confirmed")
                ]
                break
        sleep(0.05)
    else:
        raise AssertionError("Scheduled work did not finish after the CLI process exited")
    assert "test confirmation received" in (tmp_path / "gformbot-runs.csv").read_text(encoding="utf-8")
