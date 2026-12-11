import sqlite3
from contextlib import contextmanager
from uuid import UUID

import pytest
from click.testing import CliRunner

from gformbot import cli, feedback, usage_reporting


def test_feedback_payload_uses_the_same_installation_id_for_each_message(monkeypatch):
    monkeypatch.setattr(usage_reporting, "ENDPOINT", "https://usage.example.test/v1/usage")
    sent = []

    def post(url, payload):
        sent.append((url, payload))
        return (429, "137") if url.endswith("/status") else (204, None)

    monkeypatch.setattr(usage_reporting, "post_json", post)
    assert feedback.check_feedback() == (429, 137)
    assert feedback.post_feedback("test-reference", "A message 👋") == (204, None)
    assert feedback.post_feedback("next-reference", "  Another message  ") == (204, None)
    installation_id = usage_reporting.installation_id()
    assert UUID(installation_id).version == 4
    endpoint = "https://usage.example.test/v1/feedback"
    assert [url for url, _ in sent] == [endpoint + "/status", endpoint, endpoint]
    assert [payload for _, payload in sent] == [
        {"installation_id": installation_id},
        {"request_id": "test-reference", "message": "A message 👋", "installation_id": installation_id},
        {"request_id": "next-reference", "message": "Another message", "installation_id": installation_id},
    ]


def test_feedback_fails_cleanly_if_its_installation_id_cannot_be_loaded(monkeypatch):
    def fail():
        raise sqlite3.OperationalError("database busy")

    monkeypatch.setattr(usage_reporting, "ENDPOINT", "https://usage.example.test/v1/usage")
    monkeypatch.setattr(usage_reporting, "installation_id", fail)
    monkeypatch.setattr(
        usage_reporting, "post_json", lambda *args: pytest.fail("Unexpected feedback request")
    )
    assert feedback.check_feedback() == (0, None)
    assert feedback.post_feedback("test-reference", "A message") == (0, None)


@pytest.mark.parametrize("message", ["", "   ", "a" * 2001, "a\0b", "a\x7fb", "a\x85b", "a\udcffb"])
def test_feedback_rejects_invalid_text(message):
    with pytest.raises(ValueError):
        feedback.validate_message(message)


def test_feedback_accepts_unicode_and_line_breaks():
    feedback.validate_message("👍" * 2000)
    feedback.validate_message("First line\nSecond line")


@pytest.mark.parametrize(
    ("message", "answers", "statuses", "expected", "calls"),
    [
        ("", (), (), "", 0),
        ("Will cancel", (False,), (), "", 0),
        ("Helpful hint", (True,), (204,), "Feedback sent.", 1),
        ("Helpful hint", (True, True), (0, 204), "Feedback sent.", 2),
        ("Helpful hint", (True,), (429,), "You can send feedback again in 59 min 12 sec.", 1),
        ("Helpful hint", (True,), (400,), "could not accept", 1),
    ],
)
def test_more_options_feedback_flow(monkeypatch, message, answers, statuses, expected, calls):
    menu = iter(("feedback", "back"))
    confirmations = iter(answers)
    responses = iter(statuses)
    sent = []
    star_prompts = []

    def choose(*_args, star_prompt=False):
        star_prompts.append(star_prompt)
        return next(menu)

    monkeypatch.setattr(cli, "_wizard", cli._more_options)
    monkeypatch.setattr(cli, "_ask_select", choose)
    monkeypatch.setattr(cli, "_ask_text", lambda *_: message)
    monkeypatch.setattr(cli, "_ask_confirm", lambda *_: next(confirmations))
    monkeypatch.setattr(feedback, "check_feedback", lambda: (204, None))

    def send(request_id, text):
        sent.append((request_id, text))
        return next(responses), 3552

    monkeypatch.setattr(feedback, "post_feedback", send)
    result = CliRunner().invoke(cli.cli)
    assert result.exit_code == 0, result.exception
    assert expected in result.output and len(sent) == calls
    assert star_prompts == [False, 204 in statuses]
    if sent:
        assert UUID(sent[0][0]).version == 4
        assert sent == [sent[0]] * calls
        assert sent[0][1] == message


@pytest.mark.parametrize(
    ("result", "notice"),
    [
        ((429, 137), "You can send feedback again in 2 min 17 sec."),
        ((429, 8), "You can send feedback again in 8 sec."),
        ((429, None), "Feedback is temporarily limited."),
        ((503, None), "Could not check feedback availability."),
    ],
)
def test_feedback_warns_before_asking_for_any_text(monkeypatch, capsys, result, notice):
    monkeypatch.setattr(feedback, "check_feedback", lambda: result)
    monkeypatch.setattr(cli, "_ask_text", lambda *_: pytest.fail("Asked for a message while unavailable"))
    monkeypatch.setattr(feedback, "post_feedback", lambda *_: pytest.fail("Attempted to submit feedback"))
    cli._send_feedback()
    assert notice in capsys.readouterr().out


def test_more_options_checks_feedback_only_when_selected(monkeypatch, capsys):
    actions = iter(("doctor", "feedback", "feedback", "back"))
    checks = iter(((429, 137), (204, None)))
    events = []

    def choose(*args, **kwargs):
        task = next(actions)
        events.append(task)
        return task

    @contextmanager
    def status(text, **style):
        assert text == "Checking server connection..."
        assert style == {"spinner": "dots", "spinner_style": "green"}
        events.append("dots")
        yield
        events.append("done")

    def check():
        events.append("check")
        return next(checks)

    def ask_for_feedback(prompt):
        assert prompt == "Feedback (Enter to cancel)\n"
        events.append("typing")
        return ""

    monkeypatch.setattr(cli, "_ask_select", choose)
    monkeypatch.setattr(cli, "_check_setup", lambda: events.append("setup"))
    monkeypatch.setattr(cli, "_ask_text", ask_for_feedback)
    monkeypatch.setattr(cli.console, "status", status)
    monkeypatch.setattr(feedback, "check_feedback", check)
    monkeypatch.setattr(feedback, "post_feedback", lambda *_: pytest.fail("Unexpected feedback submission"))

    cli._more_options()

    assert events == [
        "doctor",
        "setup",
        "feedback",
        "dots",
        "check",
        "done",
        "feedback",
        "dots",
        "check",
        "done",
        "typing",
        "back",
    ]
    assert capsys.readouterr().out.splitlines() == ["You can send feedback again in 2 min 17 sec."]
