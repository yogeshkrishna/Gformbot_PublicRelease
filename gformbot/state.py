"""Durable submission outcomes, shared by copied plans and interrupted runs."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import previews


class UncertainSubmission(ValueError):
    """A previous attempt needs a human decision before it can be repeated."""


def _content_digest(payload):
    return hashlib.sha256(
        json.dumps(
            {k: payload.get(k) for k in ("form_fingerprint", "responses")},
            sort_keys=True,
            ensure_ascii=False,
        ).encode()
    ).hexdigest()


def batch_id(payload: dict) -> str:
    explicit = payload.get("batch_id")
    if explicit is not None:
        try:
            return str(uuid.UUID(explicit))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("The saved batch ID is invalid.") from exc
    # Legacy plans get a deterministic identity, including when the file is copied.
    immutable = {k: payload.get(k) for k in ("created_at", "form_fingerprint", "responses")}
    digest = hashlib.sha256(json.dumps(immutable, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "gformbot:" + digest))


class Journal:
    def __init__(self, identity: str):
        self.identity = identity
        self.path = previews.index_path().with_name("runs.sqlite3")

    @contextmanager
    def _database(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=10)
        try:
            connection.execute("PRAGMA synchronous=FULL")
            with connection:
                yield connection
        finally:
            connection.close()

    @contextmanager
    def _connect(self):
        with self._database() as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS responses (batch TEXT NOT NULL, response INTEGER NOT NULL, state TEXT NOT NULL, PRIMARY KEY(batch, response))"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS batches (batch TEXT PRIMARY KEY, content TEXT NOT NULL)"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS followups (batch TEXT NOT NULL, response INTEGER NOT NULL, "
                "section INTEGER NOT NULL, stage TEXT NOT NULL, content TEXT NOT NULL, "
                "log_path TEXT NOT NULL, title TEXT NOT NULL, "
                "PRIMARY KEY(batch,response,section,stage,content))"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS wave_activity (batch TEXT NOT NULL, response INTEGER NOT NULL, "
                "timestamp TEXT NOT NULL, status TEXT NOT NULL, message TEXT NOT NULL, answers TEXT NOT NULL, "
                "log_path TEXT NOT NULL, form_url TEXT NOT NULL, form_title TEXT NOT NULL)"
            )
            connection.execute("CREATE INDEX IF NOT EXISTS wave_activity_log ON wave_activity(log_path)")
            connection.execute("CREATE TABLE IF NOT EXISTS activity_logs (path TEXT PRIMARY KEY)")
            yield connection

    @contextmanager
    def _plan_storage(self):
        with self._database() as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS owned_plans (path TEXT PRIMARY KEY, batch TEXT NOT NULL, files TEXT NOT NULL)"
            )
            yield connection

    def states(self) -> dict[int, str]:
        if not self.path.exists():
            return {}
        try:
            with self._connect() as connection:
                return dict(
                    connection.execute(
                        "SELECT response, state FROM responses WHERE batch=?", (self.identity,)
                    )
                )
        except (sqlite3.Error, OSError) as exc:
            raise ValueError(f"Cannot read submission journal {self.path}: {exc}") from exc

    def record_plan_files(self, path: Path, files: list[dict]) -> None:
        """Record outputs at creation. Remembering or importing a plan never grants ownership."""
        try:
            with self._plan_storage() as connection:
                connection.execute(
                    "INSERT INTO owned_plans (path, batch, files) VALUES (?, ?, ?) "
                    "ON CONFLICT(path) DO UPDATE SET batch=excluded.batch, files=excluded.files",
                    (str(path), self.identity, json.dumps(files)),
                )
        except (sqlite3.Error, OSError) as exc:
            raise ValueError(f"Cannot record saved batch files: {exc}") from exc

    def plan_files(self, path: Path) -> list[dict] | None:
        if not self.path.is_file():
            return None
        try:
            with self._plan_storage() as connection:
                record = connection.execute(
                    "SELECT files FROM owned_plans WHERE path=? AND batch=?", (str(path), self.identity)
                ).fetchone()
            return json.loads(record[0]) if record else None
        except (sqlite3.Error, OSError) as exc:
            raise ValueError(f"Cannot check saved batch files: {exc}") from exc

    def forget_plan_files(self, path: Path) -> None:
        try:
            with self._plan_storage() as connection:
                connection.execute(
                    "DELETE FROM owned_plans WHERE path=? AND batch=?", (str(path), self.identity)
                )
        except (sqlite3.Error, OSError):
            # The files are already gone. A leftover record is scoped to this path and batch.
            pass

    def record_followups(self, response, observations, log_path, title):
        from .config import clean_path

        path = str(clean_path(log_path).resolve())
        with self._connect() as connection:
            connection.executemany(
                "INSERT OR IGNORE INTO followups VALUES(?,?,?,?,?,?,?)",
                (
                    (
                        self.identity,
                        response,
                        section,
                        stage,
                        json.dumps(block, sort_keys=True, ensure_ascii=False),
                        path,
                        title,
                    )
                    for section, stage, block in observations
                ),
            )

    def register_activity_log(self, log_path) -> None:
        """Remember a CSV destination once before a serial run starts."""
        from .config import clean_path

        try:
            with self._connect() as connection:
                connection.execute(
                    "INSERT OR IGNORE INTO activity_logs VALUES(?)", (str(clean_path(log_path).resolve()),)
                )
        except (sqlite3.Error, OSError) as exc:
            raise ValueError(f"Cannot register submission activity: {exc}") from exc

    @staticmethod
    def activity_logs() -> set[Path]:
        journal = Journal("")
        if not journal.path.exists():
            return set()
        try:
            with journal._connect() as connection:
                return {
                    Path(path)
                    for (path,) in connection.execute(
                        "SELECT path FROM activity_logs UNION SELECT log_path FROM wave_activity "
                        "UNION SELECT log_path FROM followups"
                    )
                }
        except (sqlite3.Error, OSError) as exc:
            raise ValueError(f"Cannot read saved activity locations: {exc}") from exc

    @staticmethod
    def clear_activity(log_path=None) -> int:
        """Remove activity without resetting any response state or batch identity."""
        from .config import clean_path

        journal = Journal("")
        if not journal.path.exists():
            return 0
        parameters = () if log_path is None else (str(clean_path(log_path).resolve()),)
        suffix = " WHERE log_path=?" if parameters else ""
        try:
            with journal._connect() as connection:
                connection.execute("PRAGMA secure_delete=ON")
                removed = connection.execute("DELETE FROM wave_activity" + suffix, parameters).rowcount
                removed += connection.execute("DELETE FROM followups" + suffix, parameters).rowcount
                connection.execute(
                    "DELETE FROM activity_logs WHERE path=?" if parameters else "DELETE FROM activity_logs",
                    parameters,
                )
                return removed
        except (sqlite3.Error, OSError) as exc:
            raise ValueError(f"Cannot clear saved submission activity: {exc}") from exc

    @staticmethod
    def read_wave_activity(log_path, last=20):
        """Read durable receipts in the same shape as CSV activity rows."""
        from .config import clean_path

        if type(last) is not int or last < 1:
            raise ValueError("Choose a positive number of recent results.")
        journal = Journal("")
        if not journal.path.exists():
            return []
        try:
            with journal._connect() as connection:
                cursor = connection.execute(
                    "SELECT timestamp,CAST(response AS TEXT) AS run,status,message,answers,batch AS batch_id,"
                    "form_url,form_title FROM wave_activity WHERE log_path=? ORDER BY rowid DESC LIMIT ?",
                    (str(clean_path(log_path).resolve()), last),
                )
                keys = [column[0] for column in cursor.description]
                return [dict(zip(keys, row, strict=True)) for row in cursor]
        except (sqlite3.Error, OSError) as exc:
            raise ValueError(f"Cannot read saved submission activity: {exc}") from exc

    def followups(self, *, log_path=None, last=20):
        from .config import clean_path

        if not self.path.exists():
            return []
        where, args = (
            ("batch=?", [self.identity])
            if log_path is None
            else ("log_path=?", [str(clean_path(log_path).resolve())])
        )
        with self._connect() as connection:
            rows = connection.execute(
                "WITH scoped AS (SELECT rowid AS ordinal,* FROM followups WHERE "
                + where
                + "), recent AS (SELECT batch,response,MAX(ordinal) AS newest FROM scoped "
                "GROUP BY batch,response ORDER BY newest DESC LIMIT ?) "
                "SELECT f.batch,f.response,f.section,f.stage,f.content,f.title FROM scoped f "
                "JOIN recent r ON f.batch=r.batch AND f.response=r.response ORDER BY f.ordinal",
                [*args, last],
            ).fetchall()
        return [
            dict(batch=b, response=r, section=s, stage=t, content=json.loads(c), title=title)
            for b, r, s, t, c, title in rows
        ]

    def set(
        self,
        index: int,
        state: str,
        *,
        expected_content=None,
        check_current=None,
        report=False,
        schedule_token=None,
    ):
        if state not in {"prepared", "reviewing", "attempted", "confirmed", "uncertain"}:
            raise ValueError("Unknown execution state.")
        try:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                if expected_content is not None:
                    bound = connection.execute(
                        "SELECT content FROM batches WHERE batch=?", (self.identity,)
                    ).fetchone()
                    if bound != (expected_content,):
                        raise ValueError("The batch was edited. Reopen it before submitting.")
                previous = connection.execute(
                    "SELECT state FROM responses WHERE batch=? AND response=?", (self.identity, index)
                ).fetchone()
                if previous and previous[0] == "confirmed" and state != "confirmed":
                    raise UncertainSubmission(
                        f"Response {index} is confirmed and cannot be reset by a stale execution."
                    )
                if state in {"attempted", "reviewing"}:
                    current = previous
                    if current and current[0] != "prepared":
                        raise UncertainSubmission(
                            f"Response {index} is already {current[0]}; reconcile it before another attempt."
                        )
                if check_current is not None:
                    check_current()
                if state == "attempted":
                    from .scheduled import require_available

                    require_available(connection, self.identity, schedule_token, before_send=True)
                connection.execute(
                    "INSERT INTO responses(batch,response,state) VALUES(?,?,?) ON CONFLICT(batch,response) DO UPDATE SET state=excluded.state",
                    (self.identity, index, state),
                )
                if report and state == "confirmed" and previous != ("confirmed",):
                    from .usage_reporting import record_confirmations

                    record_confirmations(connection, 1)
        except (sqlite3.Error, OSError) as exc:
            raise ValueError(f"Cannot save submission state; execution stopped: {exc}") from exc

    def bind(self, payload, *, schedule_token=None):
        from .scheduled import require_available

        signature = _content_digest(payload)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            require_available(connection, self.identity, schedule_token, payload=payload)
            previous = connection.execute(
                "SELECT content FROM batches WHERE batch=?", (self.identity,)
            ).fetchone()
            if previous and previous[0] != signature:
                raise ValueError(
                    "This batch's prepared answers were edited after execution began. Save them as a new batch before executing."
                )
            connection.execute(
                "INSERT OR IGNORE INTO batches(batch,content) VALUES(?,?)", (self.identity, signature)
            )

    def edit(self, payload, answers, write):
        """Serialize edits against submission claims; never reset response identities or outcomes."""
        if not answers or any(
            type(index) is not int or not 1 <= index <= len(payload["responses"]) for index in answers
        ):
            raise ValueError("Choose an existing response number.")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            from .scheduled import require_available

            require_available(connection, self.identity)
            bound = connection.execute(
                "SELECT content FROM batches WHERE batch=?", (self.identity,)
            ).fetchone()
            if bound is not None and bound != (_content_digest(payload),):
                raise ValueError("This batch changed. Reopen it before editing.")
            protected = set(payload.get("submitted_indices", []))
            protected.update(
                index
                for (index,) in connection.execute(
                    "SELECT response FROM responses WHERE batch=? AND state != 'prepared'", (self.identity,)
                )
            )
            if conflict := protected.intersection(answers):
                raise ValueError(
                    f"Response {min(conflict)} is submitted or needs checking and cannot be edited."
                )
            changed = {**payload, "responses": list(payload["responses"])}
            for index, answer in answers.items():
                changed["responses"][index - 1] = {str(key): value for key, value in answer.items()}
            changed["batch_id"] = payload.get("batch_id") or self.identity
            write(changed)
            # An interrupted commit after the atomic file write leaves a binding
            # mismatch, which stops execution rather than allowing stale answers.
            connection.execute(
                "INSERT INTO batches(batch,content) VALUES(?,?) ON CONFLICT(batch) DO UPDATE SET content=excluded.content",
                (self.identity, _content_digest(changed)),
            )


def atomic_json(path: Path, payload: dict, *, compact=False, buffered=False):
    """Flush before replacement so a process interruption keeps a valid document."""
    import os
    import tempfile

    temporary = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            options = {
                "ensure_ascii": False,
                "indent": None if compact else 2,
                "separators": (",", ":") if compact else None,
            }
            if buffered:
                handle.write(json.dumps(payload, **options))
            else:
                json.dump(payload, handle, **options)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


class Session:
    """Track original response IDs independently of display logs and plan copies."""

    @classmethod
    @contextmanager
    def open_for_submission(cls, path: Path, expected_digest: str | None, *, schedule_token=None):
        """Own a stable batch identity across reconciliation, submission and cleanup."""
        from .locking import FileLockError, file_lock

        snapshot = path.read_bytes()
        actual_digest = hashlib.sha256(snapshot).hexdigest()
        if expected_digest is None and schedule_token is not None:
            expected_digest = actual_digest
        if actual_digest != expected_digest:
            raise ValueError(
                "The saved preview changed while you were reviewing it. Reopen it before running."
            )
        payload = json.loads(snapshot.decode("utf-8-sig"))
        lock_path = previews.submission_lock_path(batch_id(payload))
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with ExitStack() as stack:
            try:
                stack.enter_context(file_lock(lock_path))
            except FileLockError as exc:
                raise ValueError("This batch is already running in another GFormBot session.") from exc
            yield cls(path, payload, expected_digest, schedule_token=schedule_token)

    def __init__(self, path: Path, payload: dict, expected_digest: str, *, schedule_token=None):
        from .artifacts import digest

        self.path = path
        self.payload = payload
        self.digest = expected_digest
        if digest(path) != expected_digest:
            raise ValueError(
                "The saved preview changed while you were reviewing it. Reopen it before running."
            )
        self.identity = batch_id(payload)
        self.signature = _content_digest(payload)
        self.journal = Journal(self.identity)
        self.journal.bind(payload, schedule_token=schedule_token)
        self.confirmed = set(payload.get("submitted_indices", []))
        self.outcomes = self.journal.states()
        if schedule_token is not None and any(self.outcomes.get(i) != "confirmed" for i in self.confirmed):
            raise ValueError("Saved receipts for this scheduled batch changed. Check them before retrying.")
        for index in self.confirmed:
            if self.outcomes.get(index) != "confirmed":
                self.journal.set(index, "confirmed")
                self.outcomes[index] = "confirmed"
        self.confirmed.update(i for i, state in self.outcomes.items() if state == "confirmed")
        self.ids = [i for i in range(1, len(payload["responses"]) + 1) if i not in self.confirmed]
        self._wave_pending: dict[int, int] = {}

    def uncertain(self):
        return [i for i in self.ids if self.outcomes.get(i) in {"attempted", "reviewing", "uncertain"}]

    def start(self):
        """Remember an execution choice even if the first connection fails."""
        if not self.payload.get("submission_started"):
            self.payload["submission_started"] = True
            self._save()

    def reconcile(self, index: int, submitted: bool):
        self.journal.set(index, "confirmed" if submitted else "prepared", report=submitted)
        self.outcomes[index] = "confirmed" if submitted else "prepared"
        if submitted:
            self.confirmed.add(index)
            self.ids.remove(index)
        self._save()

    def before_submit(self, local_index: int, *, schedule_token=None):
        original = self.ids[local_index - 1]
        self.journal.set(
            original,
            "attempted",
            expected_content=self.signature,
            check_current=self._check_current,
            schedule_token=schedule_token,
        )
        self.outcomes[original] = "attempted"

    def before_wave(self, local_indices):
        """Commit new send intents before dispatch, including while other sends are pending."""
        indices = list(local_indices)
        if (
            not indices
            or any(type(index) is not int or not 1 <= index <= len(self.ids) for index in indices)
            or len(set(indices)) != len(indices)
        ):
            raise ValueError("Choose distinct existing local response numbers to submit.")
        if self._wave_pending.keys() & indices:
            raise UncertainSubmission("A response is already in flight.")
        from .scheduled import require_available

        claimed = {index: self.ids[index - 1] for index in indices}
        slots = ",".join("?" for _ in claimed)
        try:
            with self.journal._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                require_available(connection, self.identity)
                bound = connection.execute(
                    "SELECT content FROM batches WHERE batch=?", (self.identity,)
                ).fetchone()
                if bound != (self.signature,):
                    raise ValueError("The batch was edited. Reopen it before submitting.")
                protected = connection.execute(
                    "SELECT response,state FROM responses WHERE batch=? AND state!='prepared' "
                    f"AND response IN ({slots}) LIMIT 1",
                    (self.identity, *claimed.values()),
                ).fetchone()
                if protected:
                    original, state = protected
                    raise UncertainSubmission(
                        f"Response {original} is already {state}; reconcile it before another attempt."
                    )
                self._check_current()
                connection.executemany(
                    "INSERT INTO responses(batch,response,state) VALUES(?,?,'attempted') "
                    "ON CONFLICT(batch,response) DO UPDATE SET state='attempted'",
                    ((self.identity, original) for original in claimed.values()),
                )
        except (sqlite3.Error, OSError) as exc:
            raise ValueError(f"Cannot save submission wave; execution stopped: {exc}") from exc
        self._wave_pending.update(claimed)
        self.outcomes.update(dict.fromkeys(claimed.values(), "attempted"))

    def settle_wave(self, outcomes, *, activity=(), followups=()):
        """Commit outcomes, activity and confirmation details in one durable transaction.

        Activity rows: (original, status, message, answers_json or blank, log_path, form_url, title).
        Follow-up rows: (original, section, stage, block, log_path, title).
        """
        from collections.abc import Mapping

        from .config import clean_path

        pending = self._wave_pending
        if (
            not isinstance(outcomes, Mapping)
            or not outcomes
            or any(
                type(index) is not int
                or index not in pending
                or outcome not in ("confirmed", "prepared", "uncertain")
                for index, outcome in outcomes.items()
            )
        ):
            raise ValueError("Settle only outstanding responses from the current submission wave.")
        settled = {pending[index]: outcome for index, outcome in outcomes.items()}
        statuses = {"confirmed": "OK", "prepared": "ERROR", "uncertain": "UNCERTAIN"}
        timestamp = datetime.now(timezone.utc).isoformat()
        saved_activity, saved_followups = [], []
        log_paths = {}

        def log_target(value):
            key = str(value)
            if key not in log_paths:
                log_paths[key] = str(clean_path(value).resolve())
            return log_paths[key]

        for original, status, message, answers, log_path, url, title in activity:
            if (
                type(original) is not int
                or original not in settled
                or status != statuses[settled[original]]
                or not all(isinstance(value, str) for value in (message, answers, url, title))
                or (answers and not isinstance(json.loads(answers), dict))
            ):
                raise ValueError("Submission activity does not match the settled response.")
            saved_activity.append(
                (
                    self.identity,
                    original,
                    timestamp,
                    status,
                    message,
                    answers,
                    log_target(log_path),
                    url,
                    title,
                )
            )
        for original, section, stage, block, log_path, title in followups:
            if (
                type(original) is not int
                or original not in settled
                or type(section) is not int
                or section < 0
                or stage not in ("intro", "section", "confirmation")
                or not isinstance(block, dict)
                or not isinstance(title, str)
                or stage == "confirmation"
                and settled[original] != "confirmed"
            ):
                raise ValueError("Form instructions do not match the settled response.")
            saved_followups.append(
                (
                    self.identity,
                    original,
                    section,
                    stage,
                    json.dumps(block, sort_keys=True, ensure_ascii=False, allow_nan=False),
                    log_target(log_path),
                    title,
                )
            )
        try:
            with self.journal._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                updated = connection.executemany(
                    "UPDATE responses SET state=? WHERE batch=? AND response=? AND state='attempted'",
                    ((outcome, self.identity, original) for original, outcome in settled.items()),
                )
                if updated.rowcount != len(settled):
                    raise UncertainSubmission("A response changed after its submission wave was claimed.")
                connection.executemany("INSERT INTO wave_activity VALUES(?,?,?,?,?,?,?,?,?)", saved_activity)
                connection.executemany(
                    "INSERT OR IGNORE INTO followups VALUES(?,?,?,?,?,?,?)", saved_followups
                )
                from .usage_reporting import record_confirmations

                record_confirmations(connection, sum(outcome == "confirmed" for outcome in settled.values()))
        except (sqlite3.Error, OSError) as exc:
            raise ValueError(f"Cannot save submission outcomes; execution stopped: {exc}") from exc
        self.outcomes.update(settled)
        self.confirmed.update(original for original, outcome in settled.items() if outcome == "confirmed")
        for index in outcomes:
            del pending[index]

    def finish_wave(self):
        """Sync the plan only when all explicitly claimed requests have durable outcomes."""
        if self._wave_pending:
            raise UncertainSubmission(
                "The submission wave has unfinished outcomes; check responses before retrying."
            )
        self._save()

    def failed(self, local_index: int, uncertain: bool):
        self._set(local_index, "uncertain" if uncertain else "prepared")

    def _set(self, local_index: int, state: str):
        original = self.ids[local_index - 1]
        self.journal.set(original, state)
        self.outcomes[original] = state

    def confirm(self, local_index: int):
        original = self.ids[local_index - 1]
        # The journal must survive a subsequent CSV log or plan-file write failure.
        self.journal.set(original, "confirmed", report=True)
        self.outcomes[original] = "confirmed"
        self.confirmed.add(original)
        self._save()

    def _save(self):
        from .locking import file_lock

        with file_lock(self.path, timeout=5):
            self._check_current()
            self.payload["batch_id"] = self.identity
            self.payload["submitted_indices"] = sorted(self.confirmed)
            atomic_json(self.path, self.payload)
            self.digest = self._digest()

    def _digest(self):
        from .artifacts import digest

        return digest(self.path)

    def _check_current(self):

        if self._digest() != self.digest:
            raise ValueError(
                "The saved preview changed during execution. Check the submission journal before retrying."
            )
