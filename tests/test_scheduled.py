import json
import shutil

import pytest
from urllib3.exceptions import ConnectTimeoutError

from gformbot import cli, local_cleanup, scheduled, transport
from gformbot.access import SubmissionUncertainError
from gformbot.artifacts import digest
from gformbot.config import QuestionConfig, RunConfig
from gformbot.schedule_window import Window
from gformbot.state import Journal, Session


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(scheduled.time, "time", lambda: 1000)
    config = RunConfig(
        "https://docs.google.com/forms/d/e/test/viewform",
        count=3,
        questions=[QuestionConfig(1, "Choice", "radio", True, ["A", "B"], entry_id="entry.1")],
    )
    path = cli._save_plan(config, [{1: "A"}, {1: "B"}, {1: "A"}])
    with Session.open_for_submission(path, config._plan_digest) as session:
        return scheduled.enqueue(session, config, Window(1000, 1060))


def test_retry_before_send_spreads_remaining_responses(job, monkeypatch):
    attempted = []

    class Client:
        def __init__(self, config, **kwargs):
            if not attempted:
                attempted.append("offline")
                raise ConnectTimeoutError("offline")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def submit(self, answer, *, before_submit, observe):
            before_submit()
            attempted.append(answer[1])
            return True, "confirmed"

    monkeypatch.setattr(transport, "Client", Client)
    monkeypatch.setattr(scheduled.time, "time", lambda: job.next_at)
    scheduled.run_due(job)
    retry = scheduled.find(job.identity)
    assert retry.active and retry.next_at > job.next_at
    assert Journal(job.identity).states() == {}

    monkeypatch.setattr(scheduled.time, "time", lambda: retry.next_at)
    scheduled.run_due(retry)
    remaining = scheduled.find(job.identity)
    assert attempted == ["offline", "A"]
    assert Journal(job.identity).states() == {1: "confirmed"}
    assert retry.next_at < remaining.next_at < remaining.end_at


def test_uncertain_post_is_never_retried(job, monkeypatch):
    class Client:
        def __init__(self, config, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def submit(self, answer, *, before_submit, observe):
            before_submit()
            raise SubmissionUncertainError("reply lost")

    monkeypatch.setattr(transport, "Client", Client)
    monkeypatch.setattr(scheduled.time, "time", lambda: job.next_at)
    scheduled.run_due(job)
    paused = scheduled.find(job.identity)
    assert not paused.active
    assert Journal(job.identity).states() == {1: "uncertain"}
    scheduled.run_due(job)
    assert scheduled.find(job.identity) == paused


def test_queued_batch_and_copy_cannot_be_submitted_edited_or_cleared(job, tmp_path):
    copy = tmp_path / "copy.json"
    shutil.copyfile(job.path, copy)
    with pytest.raises(ValueError, match="batch is scheduled"):
        with Session.open_for_submission(copy, digest(copy)):
            pytest.fail("Scheduled copy could submit")
    raw = json.loads(job.path.read_bytes())
    with pytest.raises(ValueError, match="batch is scheduled"):
        Journal(job.identity).edit(raw, {1: {1: "B"}}, lambda _: pytest.fail("Scheduled copy was editable"))
    deleted, kept, _ = local_cleanup.clear_batches(displayed={copy: digest(copy)})
    assert (deleted, kept) == (0, 2)
    assert copy.is_file() and job.path.is_file()
    assert scheduled.cancel(job)
    assert not scheduled.cancel(job)
    with Session.open_for_submission(copy, digest(copy)) as reopened:
        assert reopened.ids == [1, 2, 3]


@pytest.mark.parametrize("stop", ["expired", "cancelled"])
def test_connecting_worker_never_claims_after_cancel_or_expiry(job, monkeypatch, stop):
    class Client:
        def __init__(self, config, **kwargs):
            if stop == "expired":
                monkeypatch.setattr(scheduled.time, "time", lambda: job.end_at)
            else:
                assert scheduled.cancel(job)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def submit(self, answer, *, before_submit, observe):
            before_submit()
            pytest.fail("A stopped schedule issued a POST")

    monkeypatch.setattr(transport, "Client", Client)
    monkeypatch.setattr(scheduled.time, "time", lambda: job.next_at)
    scheduled.run_due(job)
    assert scheduled.find(job.identity).status == stop
    assert Journal(job.identity).states() == {}


def test_completed_schedule_cleans_owned_plan_and_preserves_receipts(job, monkeypatch):
    class Client:
        def __init__(self, config, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def submit(self, answer, *, before_submit, observe):
            before_submit()
            return True, "confirmed"

    monkeypatch.setattr(transport, "Client", Client)
    identity = job.identity
    for index in range(3):
        monkeypatch.setattr(scheduled.time, "time", lambda timestamp=job.next_at: timestamp)
        scheduled.run_due(job)
        job = scheduled.find(identity)
        if index < 2:
            assert json.loads(job.path.read_bytes())["submitted_indices"] == list(range(1, index + 2))
    assert job is None
    assert Journal(identity).states() == dict.fromkeys((1, 2, 3), "confirmed")


@pytest.mark.parametrize("changes", [{"submitted_indices": [1]}, {"created_at": "2026-01-02T03:00:00+00:00"}])
def test_worker_pauses_on_edited_plan(job, monkeypatch, changes):
    payload = json.loads(job.path.read_bytes())
    job.path.write_text(json.dumps({**payload, **changes}), encoding="utf-8")
    monkeypatch.setattr(scheduled.time, "time", lambda: job.next_at)
    monkeypatch.setattr(
        transport, "Client", lambda *args, **kwargs: pytest.fail("Edited plan reached transport")
    )
    scheduled.run_due(job)
    assert scheduled.find(job.identity).status == "paused"
    assert Journal(job.identity).states() == {}
