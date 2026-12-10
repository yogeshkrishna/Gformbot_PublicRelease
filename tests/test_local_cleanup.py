import json
import shutil
from contextlib import ExitStack
from uuid import uuid4

import pytest

from gformbot import cli, local_cleanup, previews
from gformbot.ai_draft import Draft
from gformbot.artifacts import describe, digest
from gformbot.config import DEFAULT_CONFIG_NAME, QuestionConfig, RunConfig, config_to_dict, save_config
from gformbot.inspector import schema_fingerprint
from gformbot.local_cleanup import clear_batches, reset_config, reset_preferences
from gformbot.locking import file_lock
from gformbot.state import Journal, batch_id


@pytest.fixture
def form(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return RunConfig(
        "https://docs.google.com/forms/d/e/test/viewform",
        questions=[QuestionConfig(1, "Name", "text", required=True, entry_id="123")],
    )


def save_batch(path, config, *, csv=(), cleanup=True, indexed=True, legacy=False, recorded=True):
    payload = {
        "kind": "gformbot-run",
        "schema_version": 1,
        "batch_id": str(uuid4()),
        "form_fingerprint": schema_fingerprint(config),
        "config": config_to_dict(config),
        "source": "fresh",
        "responses": [{"1": "Synthetic"}],
        "cleanup_on_success": cleanup,
        "temporary_files": describe(csv, path.parent),
    }
    if not legacy:
        payload["owner_path"] = str(path)
    path.write_text(json.dumps(payload), encoding="utf-8")
    identity = batch_id(payload)
    if cleanup and not legacy and recorded:
        Journal(identity).record_plan_files(path, describe(csv, path.parent))
    if indexed:
        previews.remember(path)
    return identity


def test_clear_batches_keeps_journal_copies_and_exports(form, tmp_path):
    path = tmp_path / "gformbot-responses.json"
    csv = tmp_path / "generated.csv"
    csv.write_text("Synthetic\n")
    journal = Journal(save_batch(path, form, csv=[csv]))
    journal.set(1, "uncertain")
    copy = tmp_path / "gformbot-responses-copy.json"
    shutil.copyfile(path, copy)
    previews.remember(copy)
    export = tmp_path / "export.json"
    save_batch(export, form, cleanup=False)
    legacy = tmp_path / "legacy.json"
    save_batch(legacy, form, legacy=True)
    managed = tmp_path / "custom-batch.json"
    save_batch(managed, form, indexed=False)
    unindexed = tmp_path / "gformbot-responses-unindexed.json"
    save_batch(unindexed, form, legacy=True, indexed=False)
    unrelated = tmp_path / "gformbot-responses-other.json"
    unrelated.write_text('{"projects": []}')

    assert clear_batches() == (2, 0, 3)
    assert not path.exists() and not csv.exists() and not managed.exists()
    assert all(item.exists() for item in [copy, export, legacy, unindexed, unrelated])
    assert previews._remembered() == []
    assert journal.states() == {1: "uncertain"}
    assert clear_batches() == (0, 0, 0)


def test_clear_batches_keeps_active_batches_and_user_csv(form, tmp_path):
    path = tmp_path / "gformbot-responses.json"
    csv = tmp_path / "source.csv"
    csv.write_text("User data\n")
    form.pool_file = str(csv)
    lock = previews.submission_lock_path(save_batch(path, form, csv=[csv]))
    lock.parent.mkdir(parents=True)
    with file_lock(lock):
        assert clear_batches() == (0, 1, 0)
    assert clear_batches() == (0, 1, 0)
    assert path.is_file() and csv.read_text() == "User data\n"


def test_clear_batches_keeps_active_prepared_plans_in_the_list(form, tmp_path):
    path = tmp_path / "prepared.json"
    lock = previews.submission_lock_path(save_batch(path, form, cleanup=False))
    lock.parent.mkdir(parents=True)
    with file_lock(lock):
        assert clear_batches() == (0, 1, 0)
        assert previews._remembered() == [path]
    assert clear_batches() == (0, 0, 1)
    assert path.exists() and previews._remembered() == []


def test_clear_displayed_copies_removes_only_the_confirmed_json_files(form, tmp_path):
    original = tmp_path / "backup.json"
    csv = tmp_path / "responses.csv"
    csv.write_text("Name\nSynthetic\n", encoding="utf-8")
    save_batch(original, form, csv=[csv], cleanup=False)
    copy = tmp_path / "shown-copy.json"
    shutil.copyfile(original, copy)
    previews.remember(copy)
    displayed = {copy: digest(copy)}
    lock = previews.submission_lock_path(batch_id(json.loads(copy.read_bytes())))
    lock.parent.mkdir(parents=True)

    with file_lock(lock):
        assert clear_batches(displayed=displayed) == (0, 1, 0)
        assert copy.is_file() and copy in previews._remembered()

    assert clear_batches(displayed=displayed) == (1, 0, 0)
    assert not copy.exists()
    assert original.is_file() and csv.is_file()
    assert previews._remembered() == [original]


def test_clear_displayed_old_plan_keeps_unverified_companion(form, tmp_path):
    path = tmp_path / "old.json"
    csv = tmp_path / "local.csv"
    csv.write_text("Keep this")
    save_batch(path, form, csv=[csv], recorded=False)
    assert clear_batches(displayed={path: digest(path)}) == (1, 0, 0)
    assert not path.exists() and csv.read_text() == "Keep this"


def test_clear_batches_rechecks_file_after_lock(form, tmp_path, monkeypatch):
    path = tmp_path / "gformbot-responses.json"
    save_batch(path, form)
    before = path.read_text()
    lock = local_cleanup.file_lock

    def change_when_locked(target, **kwargs):
        if target == path:
            path.write_text(before + "\n")
        return lock(target, **kwargs)

    monkeypatch.setattr(local_cleanup, "file_lock", change_when_locked)
    assert clear_batches() == (0, 1, 0)
    assert path.read_text() == before + "\n"


def test_clear_batches_preserves_active_drafts(form):
    state = {"profiles": [{"answers": {}, "position": 0, "route": None}]}
    with ExitStack() as active:
        draft = Draft.create(form, None, "", None, state, active=active)
        assert clear_batches() == (0, 1, 0)
    with file_lock(Draft.resume_lock_path(draft.path)):
        assert clear_batches() == (0, 1, 0)
    assert clear_batches() == (1, 0, 0)
    assert not draft.path.exists()


def test_clear_batches_deletes_verified_draft_copies_in_its_folder(form, tmp_path, monkeypatch):
    state = {"profiles": [{"answers": {}, "position": 0, "route": None}]}
    draft = Draft.create(form, None, "", None, state)
    copy = draft.path.with_name("$GFORMBOT_DRAFT_TEST.json")
    backup = tmp_path / "backup.json"
    damaged = draft.path.with_name("damaged.json")
    shutil.copyfile(draft.path, copy)
    shutil.copyfile(draft.path, backup)
    damaged.write_bytes(draft.path.read_bytes().replace(b'"instructions":""', b'"instructions":"edited"'))
    monkeypatch.setenv("GFORMBOT_DRAFT_TEST", "damaged")
    assert [saved.path for _, saved in cli._saved_batches()[0]] == [draft.path]

    with file_lock(Draft.active_lock_path(copy)):
        assert clear_batches() == (1, 2, 0)
        assert copy.is_file()

    assert clear_batches() == (1, 1, 0)
    assert not draft.path.exists() and not copy.exists()
    assert damaged.is_file() and backup.is_file()
    damaged.unlink()
    assert cli._saved_batches() == ([], 0)
    assert Draft.read(backup).identity == draft.identity


def test_reset_config_removes_only_recognized_config(form, tmp_path):
    explicit = tmp_path / "my-form.yaml"
    save_config(form, explicit)
    assert reset_config(explicit)
    assert not reset_config(explicit)
    default = tmp_path / DEFAULT_CONFIG_NAME
    default.write_text("example:\n  setting: true\n")
    with pytest.raises(ValueError, match="Cannot read config"):
        reset_config(default)
    assert default.is_file()
    default.write_text(f"url: {form.url}\nquestions: []\nrun_settings:\n  count: broken\n")
    assert reset_config(default)


def test_reset_preferences_preserves_other_local_state():
    state = previews.index_path().parent
    timing = state / "ai-timing"
    timing.mkdir(parents=True)
    (state / "submission-mode.json").write_text('{"mode": "parallel"}')
    (state / "api-profile.json").write_text('{"provider": "groq", "model": "test"}')
    (timing / f"{uuid4().hex}.json").write_text(
        '{"completed": true, "wall_ms": 100, "phase_ms": {}, "worker_wait_ms": {}, "requests": []}'
    )
    unrelated = timing / "unrelated.json"
    unrelated.write_text("{}")
    journal = Journal(str(uuid4()))
    journal.set(1, "confirmed")

    assert reset_preferences() == (3, [])
    assert reset_preferences() == (0, [])
    assert unrelated.read_text() == "{}"
    assert not unrelated.with_name(unrelated.name + ".lock").exists()
    assert journal.states() == {1: "confirmed"}
