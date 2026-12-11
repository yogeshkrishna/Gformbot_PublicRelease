import json

import pytest
from click.testing import CliRunner
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from gformbot import cli, previews
from gformbot.artifacts import digest
from gformbot.config import QuestionConfig, RunConfig
from gformbot.state import Journal, batch_id


@pytest.fixture
def batch():
    config = RunConfig(
        "https://docs.google.com/forms/d/e/test/viewform",
        "Review form",
        count=2,
        min_delay=0,
        max_delay=0,
        questions=[QuestionConfig(1, "Name", "text", entry_id="1", item_id="1")],
    )
    return config, [{1: "First"}, {1: "Second"}]


def test_preview_changes_stop_execution(batch, tmp_path):
    config, answers = batch
    path = cli._save_plan(config, answers, tmp_path / "plan.json")
    expected = digest(path)
    path.write_text(path.read_text() + " ")
    with pytest.raises(ValueError, match="changed while"):
        cli._track_plan(config, answers, path, expected)


def test_saved_previews_sorted_by_creation_not_edit_time_and_found_from_other_folder(
    batch, monkeypatch, tmp_path
):
    config, answers = batch
    old = cli._save_plan(config, answers, tmp_path / "old.json")
    new = cli._save_plan(config, answers, tmp_path / "new.json")
    value = json.loads(old.read_text())
    value["created_at"] = "2020-01-01T12:00:00+00:00"
    old.write_text(json.dumps(value))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    seen = []

    def select(message, choices, **kwargs):
        seen.extend(choices)
        return choices[0].value

    monkeypatch.setattr(cli, "_ask_select", select)
    selected = cli._select_saved_preview()
    assert selected.path == new
    assert [c.value.path for c in seen if isinstance(c.value, cli.SavedPreview)] == [new, old]


def test_missing_and_corrupt_previews_are_skipped(batch, monkeypatch, tmp_path):
    config, answers = batch
    path = cli._save_plan(config, answers, tmp_path / "plan.json")
    path.unlink()
    invalid = cli._save_plan(config, answers, tmp_path / "invalid.json")
    payload = json.loads(invalid.read_bytes())
    payload["form_fingerprint"] = "changed"
    invalid.write_text(json.dumps(payload), encoding="utf-8")
    (tmp_path / "gformbot-responses-corrupt.json").write_text("bad", encoding="utf-8")
    (tmp_path / "broken.json").write_text("bad")
    monkeypatch.chdir(tmp_path)
    messages = []

    def select(message, choices, **kwargs):
        assert not any(isinstance(c.value, cli.SavedPreview) for c in choices)
        return "back"

    monkeypatch.setattr(cli, "_ask_select", select)
    monkeypatch.setattr(cli, "_info", messages.append)
    assert cli._select_saved_preview() is None
    assert "Skipped 2 unreadable saved file(s)." in messages


def test_saved_list_reads_and_parses_each_plan_once(batch, monkeypatch, tmp_path):
    config, answers = batch
    path = cli._save_plan(config, answers, tmp_path / "plan.json")
    plan_text = path.read_text(encoding="utf-8")
    path.write_text(plan_text, encoding="utf-8-sig", newline="")
    read_modes, decodes = [], []
    path_type = type(path)
    open_file, loads = path_type.open, json.loads

    def track_open(candidate, mode="r", *args, **kwargs):
        if candidate == path:
            read_modes.append(mode)
        return open_file(candidate, mode, *args, **kwargs)

    def track_decode(text, *args, **kwargs):
        if text == plan_text:
            decodes.append(text)
        return loads(text, *args, **kwargs)

    monkeypatch.setattr(path_type, "open", track_open)
    monkeypatch.setattr(json, "loads", track_decode)
    matches, unreadable = cli._saved_batches()
    assert unreadable == 0 and len(matches) == 1
    assert matches[0][1].answers == answers
    assert read_modes == ["rb"] and len(decodes) == 1


def test_opening_saved_preview_rechecks_plan_and_journal(batch, monkeypatch, tmp_path):
    config, answers = batch
    path = cli._save_plan(config, answers, tmp_path / "plan.json")

    def select(message, choices, **kwargs):
        selected = choices[0].value
        assert selected.answers == answers and selected.config._submitted_indices == []
        payload = json.loads(path.read_bytes())
        payload["responses"][1]["1"] = "Updated"
        path.write_text(json.dumps(payload), encoding="utf-8")
        Journal(batch_id(payload)).set(1, "confirmed")
        return selected

    monkeypatch.setattr(cli, "_ask_select", select)
    selected = cli._select_saved_preview()
    assert selected.answers == [{1: "First"}, {1: "Updated"}]
    assert selected.config._submitted_indices == [1]
    assert selected.config._plan_digest == digest(path)


def test_saved_preview_selection_through_real_interactive_menu(batch, monkeypatch, tmp_path):
    config, answers = batch
    path = cli._save_plan(config, answers, tmp_path / "plan.json")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_INQUIRER", True)
    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=DummyOutput()):
            pipe.send_text("\r")
            selected = cli._select_saved_preview()
    assert isinstance(selected, cli.SavedPreview)
    assert selected.path == path and selected.answers == answers


def test_empty_saved_batch_menu_defaults_to_back(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_INQUIRER", True)
    monkeypatch.setattr(cli, "_ask_confirm", lambda *a, **kw: pytest.fail("Clear was selected by default"))
    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=DummyOutput()):
            pipe.send_text("\r")
            assert cli._select_saved_preview() is None


def test_interactive_menu_preserves_nested_choice_objects(batch, monkeypatch, tmp_path):
    config, answers = batch
    expected = cli.SavedPreview(tmp_path / "plan.json", config, answers)
    monkeypatch.setattr(cli, "_INQUIRER", True)
    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=DummyOutput()):
            pipe.send_text("\r")
            selected = cli._ask_select("Choose", [cli._choice(expected, "Saved preview")])
    assert selected is expected


def test_broken_preview_index_does_not_hide_current_folder_plans(batch, monkeypatch, tmp_path):
    config, answers = batch
    path = cli._save_plan(config, answers, tmp_path / "plan.json")
    previews.index_path().write_text("broken")
    monkeypatch.chdir(tmp_path)
    assert path in previews.available()


@pytest.mark.parametrize("flag", ["--dry-run", "--submit", "--yes", "--halt"])
def test_retired_execution_flags_fail_before_form_access(batch, monkeypatch, flag):
    config, _ = batch
    monkeypatch.setattr(cli, "_run_inspect", lambda *args, **kwargs: pytest.fail("No form access"))
    result = CliRunner().invoke(cli.cli, ["generate", config.url, flag])
    assert result.exit_code == 2 and "No such option" in result.output


@pytest.mark.parametrize("progress", [[0], [3], [True], [1, 1], "bad"])
def test_invalid_submission_progress_is_rejected(batch, tmp_path, progress):
    config, answers = batch
    path = cli._save_plan(config, answers, tmp_path / "plan.json")
    value = json.loads(path.read_text())
    value["submitted_indices"] = progress
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="progress is invalid"):
        cli._load_plan(path)
