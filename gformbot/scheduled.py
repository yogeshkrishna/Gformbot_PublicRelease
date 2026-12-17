"""Save scheduled batches and send due responses from a detached worker."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .locking import FileLockError, file_lock
from .previews import index_path
from .state import Journal, Session, UncertainSubmission

_COLUMNS = (
    "identity, token, path, digest, log_path, start_at, end_at, next_at, total, "
    "keep_files, failures, status, detail"
)


@dataclass(frozen=True)
class Job:
    identity: str
    token: str
    path: Path
    digest: str
    log_path: str
    start_at: float
    end_at: float
    next_at: float
    total: int
    keep_files: bool
    failures: int
    status: str
    detail: str

    @property
    def active(self):
        return self.status == "queued"


class ScheduleStopped(ValueError):
    """The selected schedule was cancelled, replaced, or expired."""


@contextmanager
def _database(*, create=False):
    journal = Journal("")
    try:
        with journal._database() as connection:
            if create:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS scheduled ("
                    "identity TEXT PRIMARY KEY, token TEXT NOT NULL, path TEXT NOT NULL, digest TEXT NOT NULL, "
                    "log_path TEXT NOT NULL, start_at REAL NOT NULL, end_at REAL NOT NULL, "
                    "next_at REAL NOT NULL, total INTEGER NOT NULL, keep_files INTEGER NOT NULL, "
                    "failures INTEGER NOT NULL, status TEXT NOT NULL, detail TEXT NOT NULL)"
                )
                connection.execute("CREATE INDEX IF NOT EXISTS scheduled_due ON scheduled(status, next_at)")
            yield connection
    except sqlite3.Error as exc:
        raise ValueError(f"Could not read or save the submission schedule: {exc}") from exc


def _has_table(connection):
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'scheduled'"
        ).fetchone()
        is not None
    )


def _read_job(row):
    if row is None:
        return None
    return Job(row[0], row[1], Path(row[2]), *row[3:])


def find(identity):
    if not Journal("").path.is_file():
        return None
    with _database() as connection:
        if not _has_table(connection):
            return None
        return _read_job(
            connection.execute(f"SELECT {_COLUMNS} FROM scheduled WHERE identity = ?", (identity,)).fetchone()
        )


def active_identities():
    if not Journal("").path.is_file():
        return set()
    with _database() as connection:
        if not _has_table(connection):
            return set()
        return {
            identity
            for (identity,) in connection.execute("SELECT identity FROM scheduled WHERE status = 'queued'")
        }


def _plan_digest(payload):
    # Sending adds receipts to the plan. All other saved form and answer data stays pinned.
    plan = {key: value for key, value in payload.items() if key not in {"batch_id", "submitted_indices"}}
    return hashlib.sha256(json.dumps(plan, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def require_available(connection, identity, token=None, *, before_send=False, payload=None):
    """Check ownership while claiming, editing, or removing a batch."""
    active = None
    if _has_table(connection):
        active = connection.execute(
            "SELECT token, end_at, digest FROM scheduled WHERE identity = ? AND status = 'queued'",
            (identity,),
        ).fetchone()
    if token is None:
        if active is not None:
            raise ValueError("This batch is scheduled. Open Continue batches to cancel its schedule.")
    elif active is None or active[0] != token:
        raise ScheduleStopped("This schedule was cancelled or replaced.")
    elif before_send and time.time() >= active[1]:
        raise ScheduleStopped("The submission window has ended.")
    elif payload is not None and _plan_digest(payload) != active[2]:
        raise ValueError("The scheduled batch file changed. Reopen it before submitting.")


def enqueue(session, config, window, *, keep_files=False):
    """Record an approved window while the caller owns the existing batch lock."""
    from .logger import validate_log_path
    from .schedule_window import Window

    if session.uncertain():
        raise UncertainSubmission("Check the uncertain responses before scheduling this batch.")
    path = session.path.resolve(strict=True)
    if session.path.is_symlink():
        raise ValueError("Choose a regular saved batch file for scheduled submission.")
    count = len(session.ids)
    start_at = max(time.time(), window.start)
    if window.end <= start_at:
        raise ValueError("The submission window has passed. Choose a new time window.")
    next_at = Window(start_at, window.end).send_times(count)[0]
    log_path = str(Path(config.log_file).expanduser().absolute())
    validate_log_path(log_path)
    session.start()
    token = uuid.uuid4().hex
    job = Job(
        session.identity,
        token,
        path,
        _plan_digest(session.payload),
        log_path,
        start_at,
        window.end,
        next_at,
        len(session.payload["responses"]),
        keep_files,
        0,
        "queued",
        "",
    )
    with _database(create=True) as connection:
        connection.execute("BEGIN IMMEDIATE")
        require_available(connection, job.identity)
        session._check_current()
        connection.execute(
            f"INSERT OR REPLACE INTO scheduled ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                job.identity,
                job.token,
                str(job.path),
                job.digest,
                job.log_path,
                job.start_at,
                job.end_at,
                job.next_at,
                job.total,
                job.keep_files,
                job.failures,
                job.status,
                job.detail,
            ),
        )
    return job


def _update(job, *, status="queued", detail="", next_at=None, failures=0):
    with _database() as connection:
        changed = connection.execute(
            "UPDATE scheduled SET status = ?, detail = ?, next_at = ?, failures = ? "
            "WHERE identity = ? AND token = ? AND status = 'queued'",
            (status, detail, job.next_at if next_at is None else next_at, failures, job.identity, job.token),
        )
        return changed.rowcount == 1


def cancel(job):
    """Stop further claims. An already claimed request can still finish."""
    return _update(job, status="cancelled", detail="Schedule cancelled. Remaining responses are saved.")


def _next_job():
    if not Journal("").path.is_file():
        return None
    with _database() as connection:
        if not _has_table(connection):
            return None
        return _read_job(
            connection.execute(
                f"SELECT {_COLUMNS} FROM scheduled WHERE status = 'queued' ORDER BY next_at, identity LIMIT 1"
            ).fetchone()
        )


def ensure_worker():
    """Wake a single detached worker when there is queued work."""
    from .schedule_process import start_worker

    if _next_job() is None:
        return False
    root = index_path().parent
    with file_lock(root / "scheduler-launch", timeout=5):
        try:
            with file_lock(root / "scheduler-worker"):
                pass
        except FileLockError:
            return True
        return start_worker()


def _finish(job, session):
    with _database() as connection:
        connection.execute(
            "DELETE FROM scheduled WHERE identity = ? AND token = ?", (job.identity, job.token)
        )
    if not job.keep_files:
        from .artifacts import cleanup

        cleanup(job.path, session.digest)


def _retry(job):
    failures = job.failures + 1
    delay = min(30, 2 ** min(failures, 5))
    _update(
        job,
        detail="Waiting for the connection to return.",
        next_at=min(time.time() + delay, job.end_at),
        failures=failures,
    )


def _send(job, session):
    from urllib3.exceptions import ConnectTimeoutError, ProtocolError, ReadTimeoutError

    from .access import FormAccessError, SubmissionRejectedError, SubmissionUncertainError
    from .config import config_from_dict
    from .execution import Runner
    from .transport import Client

    if session.uncertain():
        raise UncertainSubmission("Check Google Forms before retrying an unconfirmed response.")
    config = config_from_dict(session.payload["config"], log_file=job.log_path)
    config._instructions_known = "instructions" in session.payload["config"]
    answer = {int(key): value for key, value in session.payload["responses"][session.ids[0] - 1].items()}
    runner = Runner(config, [answer], None, session)
    try:
        with Client(config, expected_fingerprint=session.payload["form_fingerprint"]) as client:
            ok, message = runner._submit_one(
                client, 1, answer, claim=lambda: session.before_submit(1, schedule_token=job.token)
            )
            if not ok:
                raise SubmissionRejectedError(message)
    except SubmissionUncertainError as exc:
        session.failed(1, uncertain=True)
        runner.log(1, False, str(exc), uncertain=True)
        raise
    except SubmissionRejectedError as exc:
        session.failed(1, uncertain=False)
        runner.log(1, False, str(exc))
        raise
    except (ConnectTimeoutError, ProtocolError, ReadTimeoutError, FormAccessError) as exc:
        if session.uncertain():
            raise UncertainSubmission("Check Google Forms before retrying an unconfirmed response.") from exc
        if isinstance(exc, FormAccessError) and exc.state != "temporary_failure":
            raise
        _retry(job)
        return False
    session.confirm(1)
    runner.log(1, True, message)
    from .usage_reporting import schedule

    schedule()
    return True


def run_due(job):
    """Send at most one saved response, then release the batch lock."""
    if not job.active or time.time() < job.next_at:
        return
    from urllib3.exceptions import HTTPError

    from .access import SubmissionRejectedError, SubmissionUncertainError

    try:
        with Session.open_for_submission(job.path, None, schedule_token=job.token) as session:
            if not session.ids:
                _finish(job, session)
            elif time.time() >= job.end_at:
                _update(job, status="expired", detail="Window ended. Remaining responses are saved.")
            elif _send(job, session):
                remaining = len(session.ids) - 1
                if not remaining:
                    _finish(job, session)
                else:
                    now = time.time()
                    interval = (job.end_at - job.next_at) / (remaining + 0.5)
                    next_at = job.next_at + interval
                    if next_at < now + 1:
                        next_at = now + max(1, (job.end_at - now) / (remaining + 0.5))
                    _update(job, next_at=min(job.end_at, next_at))
    except ScheduleStopped as exc:
        if time.time() >= job.end_at:
            _update(job, status="expired", detail="Window ended. Remaining responses are saved.")
        else:
            _update(job, status="paused", detail=str(exc))
    except (OSError, ValueError, HTTPError, SubmissionRejectedError, SubmissionUncertainError) as exc:
        if isinstance(exc.__cause__, FileLockError):
            now = time.time()
            if now < job.end_at:
                _update(job, next_at=min(now + 1, job.end_at))
            else:
                _update(job, status="expired", detail="Window ended. Remaining responses are saved.")
        else:
            _update(job, status="paused", detail=str(exc))


def work():
    """Handle all schedules for this installation with one sleeping worker."""
    root = index_path().parent
    with ExitStack() as locks:
        try:
            locks.enter_context(file_lock(root / "scheduler-worker"))
        except FileLockError:
            return
        while True:
            job = _next_job()
            if job is None:
                # Coordinate exit with the CLI so an enqueue cannot miss a worker.
                with file_lock(root / "scheduler-launch", timeout=5):
                    if _next_job() is None:
                        locks.close()
                        return
                continue
            delay = job.next_at - time.time()
            if delay > 0:
                time.sleep(min(delay, 5))
            else:
                run_due(job)


if __name__ == "__main__":
    from .scheduled import work as run

    run()
