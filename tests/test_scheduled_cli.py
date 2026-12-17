from time import time

import pytest
from click.testing import CliRunner

from gformbot import cli, scheduled
from gformbot.config import QuestionConfig, RunConfig
from gformbot.schedule_window import Window


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(scheduled, "ensure_worker", lambda: True)
    monkeypatch.setattr(cli, "_run_submit", lambda *a, **kw: pytest.fail("Scheduled sent immediately"))
    monkeypatch.setattr(
        cli,
        "_start_submission_warmup",
        lambda *a, **kw: pytest.fail("Scheduled warmed an immediate connection"),
    )
    config = RunConfig(
        "https://docs.google.com/forms/d/e/test/viewform",
        count=2,
        questions=[QuestionConfig(1, "Choice", "radio", True, ["A", "B"], entry_id="entry.1")],
    )
    now = time()
    window = Window(now + 180, now + 360)
    return config, [{1: "A"}, {1: "B"}], window


def test_configure_schedule_returns_to_submit_menu(setup, serial_mode, monkeypatch, capsys):
    config, answers, window = setup
    path = cli._save_plan(config, answers)
    visited = []

    def choose(message, choices, **kwargs):
        visited.append(message)
        if message == "Submission mode":
            assert [choice.value for choice in choices] == ["serial", "parallel", "scheduled", "back"]
            assert kwargs["default"] == "serial"
            return "scheduled"
        assert message == "What next?"
        assert [choice.name for choice in choices if choice.value == "submission"] == ["Configure submission"]
        assert [choice.name for choice in choices if choice.value == "submit"] == ["Submit 2 responses"]
        return "submission" if visited == ["What next?"] else "submit"

    monkeypatch.setattr(cli, "_ask_select", choose)
    monkeypatch.setattr(cli, "_ask_schedule_window", lambda count, chosen=None: chosen or window)
    cli._manage_batch(config, answers, path)
    assert visited == ["What next?", "Submission mode", "What next?"]
    [(_, saved)], unreadable = cli._saved_batches()
    assert unreadable == 0 and saved.scheduled
    assert scheduled.find(saved.config._batch_identity).start_at == window.start
    assert cli._saved_submission_mode() == "serial"
    assert "You can close this terminal." in capsys.readouterr().out


def test_quick_submit_schedules_and_can_cancel_from_continue(setup, monkeypatch):
    config, answers, window = setup
    monkeypatch.setattr(cli, "_ask_select", lambda *a, **kw: "scheduled")
    cli._submission_mode()
    assert cli._saved_submission_mode() == "scheduled"

    monkeypatch.setattr(cli, "_url_prompt", lambda **kw: config.url)
    monkeypatch.setattr(cli, "_ask_number", lambda *a, **kw: len(answers))
    monkeypatch.setattr(cli, "_ask_text", lambda *a, **kw: "")
    monkeypatch.setattr(cli, "_quick_reference", lambda: None)
    monkeypatch.setattr(cli, "_ask_schedule_window", lambda count, chosen=None: chosen or window)
    monkeypatch.setattr(cli, "_run_inspect", lambda *a, **kw: config)
    monkeypatch.setattr(cli, "_prepare_ai_answers", lambda *a, **kw: answers)
    cli._quick_submit()
    [(_, saved)], _ = cli._saved_batches()
    job = scheduled.find(saved.config._batch_identity)
    assert job.active and job.start_at == window.start and job.end_at == window.end

    choices = iter([saved, None])
    monkeypatch.setattr(cli, "_select_saved_preview", lambda: next(choices))
    monkeypatch.setattr(cli, "_ask_select", lambda *a, **kw: "cancel")
    monkeypatch.setattr(cli, "_ask_confirm", lambda *a, **kw: True)
    cli._resume_batch()

    assert scheduled.find(job.identity).status == "cancelled"
    assert saved.path.is_file()
    assert cli._load_plan(saved.path)[1] == answers


def test_generate_requires_explicit_override_when_scheduled(setup, monkeypatch):
    config, _, _ = setup
    monkeypatch.setattr(cli, "_saved_submission_mode", lambda: "scheduled")
    monkeypatch.setattr(cli, "_command_answers", lambda *a, **kw: pytest.fail("Generated without a schedule"))
    result = CliRunner().invoke(cli.cli, ["generate", config.url])
    assert result.exit_code == 2
    assert "Scheduled mode needs a time window." in result.output
    assert "--parallel or --serial" in result.output
