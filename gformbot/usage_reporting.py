"""Report an installation's confirmed-response count without sending form data."""

import json
import os
import sqlite3
import sys
from contextlib import closing, contextmanager
from time import sleep, time
from uuid import uuid4

from . import previews

# Set this to the deployed HTTPS /v1/usage URL before enabling live reporting.
ENDPOINT = "https://gformbot-usage.gformbot.workers.dev/v1/usage"
_SCHEMA = """CREATE TABLE IF NOT EXISTS usage_reporting (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    installation_id TEXT NOT NULL,
    confirmed_responses INTEGER NOT NULL DEFAULT 0,
    reported INTEGER NOT NULL DEFAULT -1
)"""
_DISPATCH_SCHEMA = """CREATE TABLE IF NOT EXISTS usage_dispatch (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    token TEXT NOT NULL,
    expires REAL NOT NULL
)"""
_PENDING = (
    "SELECT installation_id, confirmed_responses FROM usage_reporting "
    "WHERE singleton=1 AND confirmed_responses>reported"
)
_LEASE_SECONDS = 20


def _configured():
    return ENDPOINT.startswith("https://")


def _path():
    return previews.index_path().with_name("runs.sqlite3")


def _initialize(connection):
    connection.execute(_SCHEMA)
    if connection.execute("SELECT 1 FROM usage_reporting WHERE singleton=1").fetchone() is None:
        connection.execute(
            "INSERT OR IGNORE INTO usage_reporting(singleton, installation_id) VALUES (1, ?)",
            (str(uuid4()),),
        )


@contextmanager
def _state(*, timeout=0.15):
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=timeout)) as connection, connection:
        yield connection


def installation_id():
    """Return the durable random installation ID without scheduling a report."""
    with _state(timeout=1) as connection:
        _initialize(connection)
        (installation,) = connection.execute(
            "SELECT installation_id FROM usage_reporting WHERE singleton=1"
        ).fetchone()
        return installation


def record_confirmations(connection, count):
    """Update the total in the transaction that confirms new responses."""
    if not count or not _configured():
        return
    statement = "UPDATE usage_reporting SET confirmed_responses=confirmed_responses+? WHERE singleton=1"
    try:
        try:
            if connection.execute(statement, (count,)).rowcount == 0:
                _initialize(connection)
                connection.execute(statement, (count,))
        except sqlite3.OperationalError as exc:
            if "no such table: usage_reporting" not in str(exc):
                raise
            _initialize(connection)
            connection.execute(statement, (count,))
    except sqlite3.Error:
        # Independent reporting state must not invalidate a submission receipt.
        # If SQLite aborted the transaction, let the journal surface that failure.
        if not connection.in_transaction:
            raise


def _reserve():
    with _state() as connection:
        _initialize(connection)
        if connection.execute(_PENDING).fetchone() is None:
            return None
        connection.execute(_DISPATCH_SCHEMA)
        token = uuid4().hex
        now = time()
        # A deadline over a minute away means the system clock moved backward.
        claim = connection.execute(
            "INSERT INTO usage_dispatch(singleton, token, expires) "
            "SELECT 1, ?, ? FROM usage_reporting "
            "WHERE singleton=1 AND confirmed_responses>reported "
            "ON CONFLICT(singleton) DO UPDATE SET token=excluded.token, expires=excluded.expires "
            "WHERE usage_dispatch.expires<=? OR usage_dispatch.expires>?",
            (token, now + _LEASE_SECONDS, now, now + 60),
        )
        return token if claim.rowcount else None


def _advance(token, sent=None, status=204):
    """Acknowledge and either claim pending work or release atomically."""
    with _state(timeout=1) as connection:
        connection.execute("BEGIN IMMEDIATE")
        if connection.execute("SELECT token FROM usage_dispatch WHERE singleton=1").fetchone() != (token,):
            return None
        if status != 204:
            connection.execute(
                "UPDATE usage_dispatch SET token='', expires=? WHERE singleton=1",
                (time() + (60 if status == 429 else 3),),
            )
            return None
        if sent is not None:
            installation, total = sent
            connection.execute(
                "UPDATE usage_reporting SET reported=MAX(reported, ?) WHERE installation_id=?",
                (total, installation),
            )
        next_report = connection.execute(_PENDING).fetchone() if _configured() else None
        if next_report is None:
            connection.execute("DELETE FROM usage_dispatch WHERE singleton=1")
        else:
            connection.execute(
                "UPDATE usage_dispatch SET expires=? WHERE singleton=1", (time() + _LEASE_SECONDS,)
            )
        return next_report


def _post(installation_id, total):
    status, _ = post_json(ENDPOINT, {"installation_id": installation_id, "confirmed_responses": total})
    return status


def post_json(endpoint, payload):
    if not endpoint.startswith("https://"):
        return 0, None
    try:
        import certifi
        import urllib3
    except ImportError:
        return 0, None

    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    pool = urllib3.PoolManager(cert_reqs="CERT_REQUIRED", ca_certs=certifi.where())
    try:
        response = pool.request(
            "POST",
            endpoint,
            body=body,
            headers={"Content-Type": "application/json"},
            retries=False,
            redirect=False,
            preload_content=False,
            timeout=urllib3.Timeout(total=10, connect=6, read=4),
        )
        try:
            return response.status, response.headers.get("Retry-After")
        finally:
            response.close()
            response.release_conn()
    except (urllib3.exceptions.HTTPError, OSError):
        return 0, None
    finally:
        pool.clear()


def _deliver(token):
    try:
        report = _advance(token)
        while report is not None:
            status = _post(*report)
            if status == 0 or 500 <= status < 600:
                sleep(0.25)
                report = _advance(token)
                if report is None:
                    return
                status = _post(*report)
            report = _advance(token, report, status)
    except (OSError, sqlite3.Error):
        # The total remains pending and the lease expires after a crash or lock timeout.
        pass


def _launch(token):
    import subprocess
    from pathlib import Path
    from threading import Thread

    options = (
        {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
        if os.name == "nt"
        else {"start_new_session": True}
    )
    process = subprocess.Popen(
        [sys.executable, "-m", "gformbot.usage_reporting", token],
        cwd=Path(__file__).resolve().parent.parent,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **options,
    )
    Thread(target=process.wait, name="gformbot-usage-reaper", daemon=True).start()


def schedule():
    """Keep pending work durable and launch at most one independent sender."""
    if not _configured():
        return
    try:
        token = _reserve()
        if token is not None:
            try:
                _launch(token)
            except OSError:
                _advance(token, status=0)
    except (OSError, sqlite3.Error, RuntimeError):
        # A reporting failure must never interrupt the CLI.
        pass


if __name__ == "__main__" and len(sys.argv) == 2:
    _deliver(sys.argv[1])
