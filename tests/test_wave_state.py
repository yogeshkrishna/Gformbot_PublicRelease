"""Submission waves keep outcomes and receipts durable together without plan rewrites."""

import json
import shutil
import uuid

import pytest

from gformbot import previews
from gformbot.artifacts import digest
from gformbot.state import Journal, Session, UncertainSubmission, atomic_json


@pytest.fixture
def saved(tmp_path, monkeypatch):
    monkeypatch.setattr(previews, "index_path", lambda: tmp_path / "state" / "previews.json")
    payload = {
        "batch_id": str(uuid.uuid4()),
        "form_fingerprint": "wave-test",
        "responses": [{"1": f"café\nمرحبا {i}"} for i in range(1, 5)],
    }
    path = tmp_path / "plan.json"
    atomic_json(path, payload)
    return path, payload, tmp_path / "activity.csv"


def session(saved):
    path, payload, _ = saved
    return Session(path, payload, digest(path))


def activity(saved, original, status="OK"):
    _, payload, log = saved
    return (
        original,
        status,
        "Google receipt",
        json.dumps(payload["responses"][original - 1]),
        log,
        "https://docs.google.com/forms/d/e/test/viewform",
        "Wave test",
    )


def followup(saved, original=1):
    return (
        original,
        0,
        "confirmation",
        {"text": "Next step", "links": ["https://example.test/join"]},
        saved[2],
        "Wave test",
    )


def test_wave_receipts_survive_restart_without_json_or_csv_update(saved):
    current = session(saved)
    original_plan = saved[0].read_bytes()
    current.before_wave([1, 2])
    current.settle_wave({1: "confirmed"}, activity=[activity(saved, 1)], followups=[followup(saved)])
    assert saved[0].read_bytes() == original_plan and not saved[2].exists()
    reopened = Session(saved[0], json.loads(original_plan), digest(saved[0]))
    assert reopened.confirmed == {1}
    assert reopened.uncertain() == [2]
    rows = Journal.read_wave_activity(saved[2], 10)
    assert len(rows) == 1
    assert {key: rows[0][key] for key in ("run", "status", "answers", "batch_id")} == {
        "run": "1",
        "status": "OK",
        "answers": activity(saved, 1)[3],
        "batch_id": current.identity,
    }
    assert reopened.journal.followups()[0]["content"] == followup(saved)[3]


def test_local_indices_respect_confirmed_original_ids(saved):
    current = session(saved)
    current.before_submit(1)
    current.confirm(1)
    reopened = Session(saved[0], json.loads(saved[0].read_bytes()), digest(saved[0]))
    assert reopened.ids == [2, 3, 4]
    reopened.before_wave([1, 2])
    reopened.settle_wave(
        {1: "uncertain", 2: "confirmed"}, activity=[activity(saved, 2, "UNCERTAIN"), activity(saved, 3)]
    )
    assert reopened.journal.states() == {1: "confirmed", 2: "uncertain", 3: "confirmed"}
    assert reopened.confirmed == {1, 3}
    assert [row["run"] for row in Journal.read_wave_activity(saved[2], 1)] == ["3"]
    assert Journal.read_wave_activity(saved[2].with_name("other.csv"), 10) == []


def test_clearing_activity_keeps_duplicate_protection_and_other_logs(saved, tmp_path):
    from gformbot.logger import clear_activity, clear_all_activity, log_result

    current = session(saved)
    current.before_wave([1, 2])
    current.settle_wave(
        {1: "confirmed", 2: "uncertain"},
        activity=[activity(saved, 1), activity(saved, 2, "UNCERTAIN")],
        followups=[followup(saved)],
    )
    selected = saved[2]
    other = tmp_path / "other-dir" / "other.csv"
    for path in (selected, other):
        log_result(path, 1, None, True, "confirmed")
    current.journal.record_followups(1, [(2, "section", {"text": "Other"})], other, "Other form")

    clear_activity(selected)
    assert not selected.exists()
    assert Journal.read_wave_activity(selected) == []
    assert current.journal.followups(log_path=selected) == []
    assert Journal.activity_logs() == {other}
    assert other.is_file() and current.journal.followups(log_path=other)

    unrelated = tmp_path / "unrelated.csv"
    unrelated.write_text("own,answers\nkeep,both\n", encoding="utf-8")
    with pytest.raises(ValueError, match="different format"):
        clear_activity(unrelated)
    removed, skipped = clear_all_activity(unrelated, tmp_path / "missing.csv")
    assert removed == 2 and skipped == [unrelated]
    assert unrelated.read_text(encoding="utf-8") == "own,answers\nkeep,both\n"
    assert not other.exists()
    assert current.journal.followups(log_path=other) == []
    assert Journal.activity_logs() == set()
    assert current.journal.states() == {1: "confirmed", 2: "uncertain"}
    reopened = session(saved)
    assert reopened.confirmed == {1}
    assert reopened.uncertain() == [2]


@pytest.mark.parametrize("indices", [[], [0], [True], [1, 1], [5]])
def test_invalid_wave_does_not_claim_any_response(saved, indices):
    current = session(saved)
    with pytest.raises(ValueError):
        current.before_wave(indices)
    assert current.journal.states() == {}


def test_entire_wave_is_rejected_if_one_row_is_already_protected(saved):
    current = session(saved)
    current.journal.set(2, "confirmed")
    with pytest.raises(UncertainSubmission):
        current.before_wave([1, 2])
    assert current.journal.states() == {2: "confirmed"}
    assert not current.outcomes


@pytest.mark.parametrize("change", ["plan", "binding"])
def test_plan_and_batch_binding_are_verified_before_claim(saved, change):
    current = session(saved)
    if change == "plan":
        saved[0].write_text("{}", encoding="utf-8")
    else:
        with current.journal._connect() as connection:
            connection.execute("UPDATE batches SET content='changed' WHERE batch=?", (current.identity,))
    with pytest.raises(ValueError):
        current.before_wave([1, 2])
    assert current.journal.states() == {}


def test_outcome_and_receipt_writes_rollback_together(saved):
    current = session(saved)
    current.before_wave([1, 2])
    with current.journal._connect() as connection:
        connection.execute(
            "CREATE TRIGGER reject_followup BEFORE INSERT ON followups "
            "BEGIN SELECT RAISE(ABORT,'injected receipt failure'); END"
        )
    with pytest.raises(ValueError, match="injected receipt failure"):
        current.settle_wave(
            {1: "confirmed", 2: "confirmed"},
            activity=[activity(saved, 1), activity(saved, 2)],
            followups=[followup(saved)],
        )
    assert current.journal.states() == {1: "attempted", 2: "attempted"}
    assert current.outcomes == {1: "attempted", 2: "attempted"} and not current.confirmed
    assert Journal.read_wave_activity(saved[2], 10) == []
    assert current.journal.followups() == []


def test_claim_transaction_rolls_back_on_second_insert(saved):
    current = session(saved)
    with current.journal._connect() as connection:
        connection.execute(
            "CREATE TRIGGER reject_claim BEFORE INSERT ON responses WHEN NEW.response=2 "
            "BEGIN SELECT RAISE(ABORT,'injected claim failure'); END"
        )
    with pytest.raises(ValueError, match="injected claim failure"):
        current.before_wave([1, 2])
    assert current.journal.states() == {} and not current.outcomes


def test_settlement_cannot_reset_unclaimed_or_previously_settled_rows(saved):
    current = session(saved)
    current.before_wave([1, 2])
    with pytest.raises(ValueError):
        current.settle_wave({3: "prepared"})
    with pytest.raises(UncertainSubmission):
        current.before_wave([2, 3])
    current.settle_wave({1: "confirmed"})
    with pytest.raises(ValueError):
        current.settle_wave({1: "prepared"})
    current.settle_wave({2: "prepared"})
    assert current.journal.states() == {1: "confirmed", 2: "prepared"}


def test_disjoint_claims_can_finish_while_an_earlier_response_is_in_flight(saved):
    current = session(saved)
    current.before_wave([1, 2])
    current.settle_wave({2: "confirmed"}, activity=[activity(saved, 2)])
    current.before_wave([3])
    current.settle_wave({3: "confirmed"}, activity=[activity(saved, 3)])

    with pytest.raises(UncertainSubmission, match="unfinished"):
        current.finish_wave()
    reopened = session(saved)
    assert reopened.confirmed == {2, 3}
    assert reopened.uncertain() == [1]
    assert reopened.journal.states() == {1: "attempted", 2: "confirmed", 3: "confirmed"}

    current.settle_wave({1: "confirmed"}, activity=[activity(saved, 1)])
    current.finish_wave()
    assert json.loads(saved[0].read_bytes())["submitted_indices"] == [1, 2, 3]
    assert [row["run"] for row in Journal.read_wave_activity(saved[2], 10)] == ["1", "3", "2"]


@pytest.mark.parametrize("wrong", ["status", "answer_shape", "confirmation"])
def test_receipt_identity_and_status_must_match_outcome(saved, wrong):
    current = session(saved)
    current.before_wave([1])
    record = list(activity(saved, 1))
    notes = []
    if wrong == "status":
        record[1] = "ERROR"
    elif wrong == "answer_shape":
        record[3] = '["not an answer object"]'
    else:
        notes = [followup(saved, 2)]
    with pytest.raises(ValueError):
        current.settle_wave({1: "confirmed"}, activity=[tuple(record)], followups=notes)
    assert current.journal.states() == {1: "attempted"}
    assert Journal.read_wave_activity(saved[2], 10) == []


def test_activity_keeps_normalized_answers_and_finish_saves_once(saved, monkeypatch):
    current = session(saved)
    current.before_wave([1, 2])
    record = list(activity(saved, 1))
    record[3] = '{"1":"normalized answer","2":""}'
    current.settle_wave({1: "confirmed"}, activity=[tuple(record)])
    assert Journal.read_wave_activity(saved[2], 1)[0]["answers"] == record[3]
    with pytest.raises(UncertainSubmission, match="unfinished"):
        current.finish_wave()
    assert json.loads(saved[0].read_bytes()).get("submitted_indices", []) == []
    current.settle_wave({2: "prepared"})
    writes = []
    save = current._save

    def record_save():
        writes.append(True)
        save()

    monkeypatch.setattr(current, "_save", record_save)
    current.finish_wave()
    assert writes == [True]
    assert json.loads(saved[0].read_bytes())["submitted_indices"] == [1]


@pytest.mark.parametrize("copy", [False, True])
def test_submission_lock_uses_batch_identity_for_serial_and_wave(saved, copy):
    path = saved[0]
    other = path.with_name("copied.json") if copy else path
    if copy:
        shutil.copyfile(path, other)
    with Session.open_for_submission(path, digest(path)):
        with pytest.raises(ValueError, match="already running"):
            with Session.open_for_submission(other, digest(other)):
                pytest.fail("A competing submission acquired the same batch")
    with Session.open_for_submission(other, digest(other)) as reopened:
        assert reopened.identity == saved[1]["batch_id"]


def test_reading_missing_activity_does_not_create_database(saved):
    assert Journal.read_wave_activity(saved[2], 20) == []
    assert not Journal("").path.exists()
