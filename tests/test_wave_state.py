"""Lock a saved batch throughout submission."""

import shutil
import uuid

import pytest

from gformbot import previews
from gformbot.artifacts import digest
from gformbot.state import Session, atomic_json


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
