"""The start menu opens ready and interrupted saved batches."""

import json
from io import StringIO

import pytest
from click.testing import CliRunner
from rich.console import Console

from gformbot import cli, previews
from gformbot.config import QuestionConfig, RunConfig
from gformbot.state import Journal, batch_id


@pytest.fixture
def batch_files(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    def create(name="Survey", count=50, *, confirmed=0, state=None, started=False):
        config = RunConfig(
            "https://docs.google.com/forms/d/e/test/viewform",
            form_title=name,
            count=count,
            questions=[QuestionConfig(1, "Answer", "text", True, entry_id="1", item_id="1")],
        )
        path = cli._save_plan(
            config, [{1: f"Exact answer {i}"} for i in range(count)], cleanup_on_success=False
        )
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["submitted_indices"] = list(range(1, confirmed + 1))
        if started:
            payload["submission_started"] = True
        path.write_text(json.dumps(payload), encoding="utf-8")
        if state:
            Journal(batch_id(payload)).set(confirmed + 1, state)
        return path

    return create


def test_start_menu_offers_continue_batches_for_unstarted_answers(batch_files, monkeypatch):
    batch_files()
    seen = []
    monkeypatch.setattr(cli, "_print_banner", lambda: None)
    monkeypatch.setattr(
        cli, "_ask_select", lambda message, choices, **kw: seen.extend(c.name for c in choices) or "exit"
    )
    cli._wizard()
    assert seen == ["Quick submit", "Start a new form", "Continue batches", "More options", "Exit"]


def test_welcome_is_shown_once_for_interactive_wizard_launches(monkeypatch):
    output = StringIO()
    terminal = Console(file=output, width=52, record=True, legacy_windows=False)
    monkeypatch.setattr(cli, "console", terminal)
    monkeypatch.setattr(cli, "_ask_select", lambda *args, **kwargs: "exit")

    monkeypatch.setattr(cli, "_INQUIRER", False)
    cli._wizard()
    assert "Welcome to GFormBot!" not in terminal.export_text()

    monkeypatch.setattr(cli, "_INQUIRER", True)
    cli._wizard()
    welcome = terminal.export_text()
    assert "╭─ Welcome to GFormBot!" in welcome
    body = " ".join(line.strip(" │") for line in welcome.splitlines() if line.startswith("│"))
    assert "First time? Choose Start a new form and paste your public Google Form link." in body
    assert "Feeling stuck? Use gformbot --help to figure your way out :)" in body
    assert all(len(line) <= 52 for line in welcome.splitlines())
    cli._wizard()
    assert "Welcome to GFormBot!" not in terminal.export_text()


def test_star_suggestion_is_only_shown_after_first_complete_batch(monkeypatch):
    shown = []
    monkeypatch.setattr(cli, "_INQUIRER", True)
    monkeypatch.setattr(cli, "_print_star_prompt", lambda: shown.append(True))
    config = RunConfig("https://docs.google.com/forms/d/e/test/viewform")
    config._requested_count = 2

    cli._offer_star(config, 2, False)
    cli._offer_star(config, 1, True)
    assert shown == []
    cli._offer_star(config, 2, True)
    cli._offer_star(config, 2, True)
    assert shown == [True]


@pytest.mark.parametrize(
    "progress", [{"confirmed": 35}, {"state": "uncertain"}, {"state": "prepared"}, {"started": True}]
)
def test_started_batch_is_available_without_regeneration(batch_files, monkeypatch, progress):
    path = batch_files(**progress)
    selected, _ = cli._saved_batches()
    assert len(selected) == 1 and selected[0][1].path == path.resolve()
    managed = []
    menus = []
    messages = []

    def choose(message, choices, **kw):
        menus.append([choice.name for choice in choices])
        if message == "Start":
            return "exit" if managed else "saved"
        return next(choice.value for choice in choices if isinstance(choice.value, cli.SavedPreview))

    monkeypatch.setattr(cli, "_ask_select", choose)

    def manage(config, answers, path, **kw):
        assert messages[-1] == "Form: Survey"
        managed.append((config, answers, path, kw))

    monkeypatch.setattr(cli, "_info", messages.append)
    monkeypatch.setattr(cli, "_manage_batch", manage)
    monkeypatch.setattr(
        cli, "_generate", lambda *a, **kw: pytest.fail("Continuing submission must not regenerate answers")
    )
    cli._wizard()
    assert "Continue batches" in menus[0]
    assert all("Survey" not in label for label in menus[1])
    assert managed[0][1] == [{1: f"Exact answer {i}"} for i in range(50)]
    assert managed[0][3] == {}


def test_recovery_labels_show_confirmed_progress_and_creation_time(batch_files):
    batch_files(confirmed=35, state="uncertain")
    matches, _ = cli._saved_batches()
    created, batch = matches[0]
    timestamp = cli.datetime.fromtimestamp(created)
    assert cli._batch_label(batch, created) == f"35/50 submitted | {timestamp:%a, %d %b %Y %H:%M}"
    assert batch.config._outcomes[36] == "uncertain"


def test_fully_submitted_and_legacy_ai_files_are_not_recovery_jobs(batch_files, tmp_path):
    from gformbot.ai_draft import Draft

    batch_files(count=2, confirmed=2)
    old_job = tmp_path / "gformbot-generation.json"
    data = '{"kind":"gformbot-generation","responses":[null]}'
    old_job.write_text(data, encoding="utf-8")
    previews.remember(old_job)
    assert cli._saved_batches() == ([], 0)
    with pytest.raises(ValueError, match="Choose a GFormBot AI draft"):
        Draft.load(old_job, RunConfig("https://docs.google.com/forms/d/e/test/viewform"))
    assert old_job.read_text(encoding="utf-8") == data


def test_prepared_answers_remain_available_in_continue_batches(batch_files, monkeypatch):
    path = batch_files(count=2)
    monkeypatch.setattr(
        cli,
        "_ask_select",
        lambda message, choices, **kw: next(
            c.value for c in choices if isinstance(c.value, cli.SavedPreview)
        ),
    )
    selected = cli._select_saved_preview()
    assert selected.path == path.resolve()
    assert selected.answers == [{1: "Exact answer 0"}, {1: "Exact answer 1"}]


def test_clear_saved_batches_deletes_the_prepared_plans_shown(batch_files, monkeypatch, capsys):
    plans = [batch_files(count=2), batch_files(count=2, state="uncertain")]
    recovery = Journal(batch_id(json.loads(plans[1].read_bytes())))
    selections = iter(["clear", "clear", "clear", "back"])
    confirmations = iter([False, True, True])
    expected_counts = iter([2, 2, 0, 0])

    def choose(message, choices, default=None):
        selection = next(selections)
        assert message == "Continue batches" and selection in [option.value for option in choices]
        assert sum(isinstance(option.value, cli.SavedPreview) for option in choices) == next(expected_counts)
        return selection

    monkeypatch.setattr(cli, "_ask_select", choose)
    monkeypatch.setattr(cli, "_ask_confirm", lambda *a, **kw: next(confirmations))
    assert cli._select_saved_preview() is None
    assert not any(path.exists() for path in plans)
    assert recovery.states() == {1: "uncertain"}
    assert cli._saved_batches() == ([], 0)
    output = capsys.readouterr().out
    assert "Deleted 2 saved files." in output
    assert "Deleted 0" not in output
    assert "Nothing to clear." in output


def test_clear_saved_batches_leaves_changed_plans_listed(batch_files, monkeypatch, capsys):
    path = batch_files(count=2)
    actions = iter(["clear", "back"])

    def confirm(message):
        path.write_bytes(path.read_bytes() + b"\n")
        return True

    def choose(message, choices, **kwargs):
        assert any(isinstance(choice.value, cli.SavedPreview) for choice in choices)
        return next(actions)

    monkeypatch.setattr(cli, "_ask_select", choose)
    monkeypatch.setattr(cli, "_ask_confirm", confirm)
    assert cli._select_saved_preview() is None
    assert path.exists()
    assert "Kept 1 file" in capsys.readouterr().out


def test_clear_saved_batches_is_offered_when_only_unreadable_files_remain(
    batch_files, tmp_path, monkeypatch, capsys
):
    broken = tmp_path / "gformbot-responses-unreadable.json"
    broken.write_text("{broken", encoding="utf-8")
    actions = iter(["clear", "back"])

    def choose(message, choices, default=None):
        assert message == "Continue batches"
        assert [choice.value for choice in choices] == ["clear", "refresh", "back"]
        assert default == "back"
        return next(actions)

    monkeypatch.setattr(cli, "_ask_select", choose)
    monkeypatch.setattr(cli, "_ask_confirm", lambda message: True)
    assert cli._select_saved_preview() is None
    assert "unreadable" in capsys.readouterr().out
    assert broken.read_text(encoding="utf-8") == "{broken"


def test_more_options_contains_setup_activity_feedback_and_back(monkeypatch):
    choices_seen, calls = [], []
    selections = iter(["more", "doctor", "feedback", "back", "exit"])

    def choose(message, choices, **kw):
        choices_seen.append((message, [choice.name for choice in choices]))
        return next(selections)

    monkeypatch.setattr(cli, "_saved_batches", lambda **kw: ([], 0))
    monkeypatch.setattr(cli, "_ask_select", choose)
    monkeypatch.setattr(cli, "_check_setup", lambda: calls.append(("doctor",)))
    monkeypatch.setattr(cli, "_send_feedback", lambda: calls.append(("feedback",)))
    cli._wizard()
    assert choices_seen[1] == (
        "More options",
        ["Check setup", "View recent activity", "Send feedback", "Back"],
    )
    assert calls == [("doctor",), ("feedback",)]


def test_recent_activity_shows_summary_and_returns_to_more_options(monkeypatch, tmp_path, capsys):
    from gformbot.logger import log_result

    monkeypatch.chdir(tmp_path)
    log_result(
        "gformbot-runs.csv",
        1,
        {1: "Full answer"},
        True,
        "Submitted",
        form_title="Activity fixture",
    )
    menus = []

    def choose(message, choices, **options):
        assert message == "More options"
        menus.append(message)
        return "activity" if len(menus) == 1 else "back"

    monkeypatch.setattr(cli, "_ask_select", choose)
    cli._more_options()

    assert len(menus) == 2
    output = capsys.readouterr().out
    assert "Recent activity" in output and "Activity fixture" in output and "Success" in output
    assert "Full answer" not in output


def test_submission_mode_is_remembered_until_changed(batch_files, monkeypatch):
    from gformbot.artifacts import digest
    from gformbot.execution import Runner
    from gformbot.state import Session

    path = batch_files(count=2)
    choices = iter(
        [
            "more",
            "doctor",
            "submission",
            "parallel",
            "back",
            "back",
            "quick",
            "exit",
        ]
    )
    selected = []

    def choose(message, options, **kwargs):
        choice = next(choices)
        assert choice in {option.value for option in options}, message
        if message == "Check setup":
            assert options[0].value == kwargs.get("default") == "submission"
        if message == "Submission mode":
            assert options[0].name == "One at a time (safest, submits in order)"
            assert options[1].name == "Parallel (experimental, responses can arrive out of order)"
            assert kwargs["default"] == "parallel"
        return choice

    def submit():
        config, answers = cli._load_plan(path)
        cli._submit_wizard_plan(config, answers, path, keep_files=True, automatic=True)

    def run(self, *, compact, **options):
        assert compact
        with (
            pytest.raises(ValueError, match="already running"),
            Session.open_for_submission(path, digest(path)),
        ):
            pass
        selected.append(options)
        return True

    monkeypatch.setattr(cli, "_ask_select", choose)
    monkeypatch.setattr(cli, "_quick_submit", submit)
    monkeypatch.setattr(Runner, "run", run)
    runner = CliRunner()
    result = runner.invoke(cli.cli)
    assert result.exit_code == 0, result.exception
    assert "until you exit" not in result.output
    result = runner.invoke(cli.cli, ["doctor"])
    assert result.exit_code == 0
    assert "Parallel (experimental" in result.output
    choices = iter(
        [
            "quick",
            "more",
            "doctor",
            "submission",
            "serial",
            "back",
            "back",
            "quick",
            "exit",
        ]
    )
    result = runner.invoke(cli.cli)
    assert result.exit_code == 0, result.exception
    choices = iter(["quick", "exit"])
    result = runner.invoke(cli.cli)
    assert result.exit_code == 0, result.exception
    assert selected == [{"parallel": True, "preview": None}] * 2 + [{}, {}]


@pytest.mark.parametrize("payload", ['{"mode": "unknown"}', "{"])
def test_invalid_submission_preference_falls_back_to_serial(payload):
    path = previews.index_path().with_name("submission-mode.json")
    path.parent.mkdir(parents=True)
    path.write_text(payload, encoding="utf-8")

    result = CliRunner().invoke(cli.cli, ["doctor"])

    assert result.exit_code == 0
    assert "One at a time" in result.output


def test_old_ai_jobs_are_not_listed_by_preview(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    job = tmp_path / "gformbot-generation.json"
    job.write_text('{"kind":"gformbot-generation","responses":[null]}', encoding="utf-8")
    monkeypatch.setattr(cli.click, "launch", lambda *a: pytest.fail("Old AI jobs should not be listed"))
    cli.preview.callback(None)
    assert job.is_file()


def test_quick_submit_backtracks_between_fields_before_submitting(monkeypatch):
    counts = iter([3, 7])
    submitted = []

    def instructions(*_, **__):
        if not submitted:
            submitted.append("back")
            raise cli.PromptBack()
        return "Fictional profiles"

    monkeypatch.setattr(cli, "_url_prompt", lambda **kw: "FORM_URL")
    monkeypatch.setattr(cli, "_ask_number", lambda *a, **kw: next(counts))
    monkeypatch.setattr(cli, "_ask_text", instructions)
    monkeypatch.setattr(cli, "_ask_confirm", lambda *a, **kw: False)
    config = RunConfig("FORM_URL")
    answers = [{}]
    monkeypatch.setattr(cli, "_run_inspect", lambda url, *, display: config)
    monkeypatch.setattr(
        cli,
        "_prepare_ai_answers",
        lambda config, reference, instructions, **options: (
            submitted.append((config.count, reference, instructions)) or answers
        ),
    )
    monkeypatch.setattr(cli, "_save_plan", lambda *a, **kw: "PLAN_PATH")
    monkeypatch.setattr(cli, "_submit_wizard_plan", lambda *a, **kw: submitted.append((a, kw)))
    cli._quick_submit()
    assert submitted == [
        "back",
        (7, None, "Fictional profiles"),
        ((config, answers, "PLAN_PATH"), {"automatic": True}),
    ]


def test_view_questions_returns_to_answer_sources(monkeypatch):
    config = RunConfig("https://docs.google.com/forms/d/e/test/viewform")
    selections = iter(["inspect", "own"])
    displayed = []

    def choose(message, choices, **kwargs):
        assert message == "Where should the answers come from?"
        assert any(choice.name == "View this form's questions" for choice in choices)
        return next(selections)

    monkeypatch.setattr(cli, "_ask_select", choose)
    monkeypatch.setattr(cli, "_show_form", displayed.append)
    monkeypatch.setattr(cli, "_prepare_source", lambda *a: [{1: "answer"}])
    monkeypatch.setattr(cli, "_save_plan", lambda *a, **kw: "saved.json")
    monkeypatch.setattr(cli, "_manage_batch", lambda *a: None)
    cli._form_choices(config)
    assert displayed == [config]


def test_menu_pointer_uses_plain_ascii(monkeypatch):
    from InquirerPy import inquirer

    monkeypatch.setattr(cli, "_INQUIRER", True)

    def select(**kwargs):
        assert kwargs["pointer"] == ">"

    monkeypatch.setattr(inquirer, "select", select)
    monkeypatch.setattr(cli, "run_prompt", lambda _: "saved")
    assert cli._ask_select("Choose", [cli._choice("saved", "Continue batches")]) == "saved"


@pytest.mark.parametrize(
    ("platform", "display", "command"),
    [
        ("darwin", None, ("pbpaste",)),
        ("linux", "WAYLAND_DISPLAY", ("wl-paste", "--no-newline")),
        ("linux", "DISPLAY", ("xclip", "-selection", "clipboard", "-out")),
    ],
)
def test_clipboard_reads_a_form_link_from_the_desktop(monkeypatch, platform, display, command):
    link = "https://docs.google.com/forms/d/e/example/viewform?usp=sharing"
    monkeypatch.setattr(cli.sys, "platform", platform)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("DISPLAY", raising=False)
    if display:
        monkeypatch.setenv(display, "test-display")
    monkeypatch.setattr(cli.shutil, "which", lambda name: name)
    monkeypatch.setitem(cli.sys.modules, "pyperclip", None)

    def read(args, **options):
        assert tuple(args) == command
        assert options["timeout"] <= 0.5
        return cli.subprocess.CompletedProcess(args, 0, f"{link}\n")

    monkeypatch.setattr(cli.subprocess, "run", read)
    assert cli._clipboard_url() == link


def test_linux_clipboard_falls_back_if_wayland_read_fails(monkeypatch):
    monkeypatch.setattr(cli.sys, "platform", "linux")
    monkeypatch.setenv("WAYLAND_DISPLAY", "test-wayland")
    monkeypatch.setenv("DISPLAY", "test-x11")
    monkeypatch.setattr(cli.shutil, "which", lambda name: None if name == "xclip" else name)
    readers = []

    def read(args, **options):
        readers.append(args[0])
        if args[0] == "wl-paste":
            raise cli.subprocess.TimeoutExpired(args, options["timeout"])
        return cli.subprocess.CompletedProcess(args, 0, "https://forms.gle/clipboard")

    monkeypatch.setattr(cli.subprocess, "run", read)
    assert cli._clipboard_url() == "https://forms.gle/clipboard"
    assert readers == ["wl-paste", "xsel"]


def test_headless_linux_does_not_launch_clipboard_commands(monkeypatch):
    monkeypatch.setattr(cli.sys, "platform", "linux")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setattr(cli.shutil, "which", lambda *_: pytest.fail("Unexpected clipboard lookup."))
    assert cli._clipboard_url() is None


def test_noninteractive_url_prompt_does_not_read_the_clipboard(monkeypatch):
    link = "https://forms.gle/typed"
    monkeypatch.setattr(cli, "_INQUIRER", False)
    monkeypatch.setattr(cli, "_clipboard_url", lambda: pytest.fail("Unexpected clipboard access."))
    monkeypatch.setattr(cli, "_ask_text", lambda *a, **kw: link)
    assert cli._url_prompt() == link


def test_back_after_declining_clipboard_returns_to_previous_step(monkeypatch):
    confirmations = []
    monkeypatch.setattr(cli, "_INQUIRER", True)
    monkeypatch.setattr(cli, "_clipboard_url", lambda: "https://forms.gle/clipboard")

    def decline(*args, **kwargs):
        assert not confirmations, "Back must not reopen a declined clipboard confirmation."
        confirmations.append(True)
        return False

    def go_back(*args, **kwargs):
        raise cli.PromptBack

    monkeypatch.setattr(cli, "_ask_confirm", decline)
    monkeypatch.setattr(cli, "_ask_text", go_back)
    with pytest.raises(cli.PromptBack):
        cli._url_prompt()


def test_csv_clipboard_only_returns_an_existing_csv_path(monkeypatch, tmp_path):
    csv = tmp_path / "answer sheet.CSV"
    csv.write_text("Q1\nExample\n", encoding="utf-8")
    directory = tmp_path / "directory.csv"
    directory.mkdir()
    inputs = [
        (f'"{csv}"\n', str(csv.resolve())),
        (str(directory), None),
        (str(tmp_path / "missing.csv"), None),
        ("https://example.invalid/answers.csv", None),
        (f"{csv}\nAnother line", None),
    ]
    for clipboard, expected in inputs:
        monkeypatch.setattr(cli, "_clipboard_text", lambda value=clipboard: value)
        assert cli._clipboard_csv() == expected


@pytest.mark.skipif(cli.os.name == "nt", reason="Finder drag-and-drop uses POSIX path escapes.")
def test_csv_clipboard_accepts_a_shell_escaped_path(monkeypatch, tmp_path):
    path = tmp_path / "résumé data.csv"
    path.touch()
    monkeypatch.setattr(cli, "_clipboard_text", lambda: str(path).replace(" ", r"\ "))
    assert cli._clipboard_csv() == str(path.resolve())


@pytest.mark.parametrize("kind", ["form", "csv"])
@pytest.mark.parametrize(
    ("already_copied", "already_typing", "decision", "text_prompt_count"),
    [
        (False, False, "\r", 1),
        (False, False, "n", 2),
        (False, True, None, 1),
        (True, False, "\r", 0),
        (True, False, "n", 1),
    ],
    ids=["late-copy-default-yes", "late-copy-decline", "typing", "preloaded-yes", "preloaded-decline"],
)
def test_clipboard_input_requires_confirmation(
    monkeypatch, tmp_path, kind, already_copied, already_typing, decision, text_prompt_count
):
    from asyncio import sleep

    from InquirerPy import inquirer
    from prompt_toolkit import output
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    if kind == "csv":
        from gformbot import file_picker

        clipboard_value = tmp_path / "clipboard résumé.CSV"
        typed_value = tmp_path / "typed.csv"
        for path in (clipboard_value, typed_value):
            path.write_text("Q1\nExample\n", encoding="utf-8")
        clipboard_text = f'"{clipboard_value}"'
        confirmation = "Use the CSV path in your clipboard?"
        ask = cli._select_csv
        monkeypatch.setattr(file_picker, "available", lambda: False)
    else:
        clipboard_value = clipboard_text = "https://forms.gle/clipboard"
        typed_value = "https://forms.gle/typed"
        confirmation = "Use the form URL in your clipboard?"
        ask = cli._url_prompt
    copied = clipboard_text if already_copied else ""
    text, confirm = inquirer.text, inquirer.confirm
    run_prompt = cli.run_prompt
    opened = []
    offered = []
    monkeypatch.setattr(cli, "_INQUIRER", True)
    monkeypatch.setattr(cli.console, "no_color", False)

    def check_prompt(prompt, **kwargs):
        if isinstance(prompt, confirm):
            fragments = prompt._session.message()
            assert ("class:input", str(clipboard_value)) in fragments
            assert ("class:question", f" {confirmation} ") in fragments
            assert any(style == "class:instruction" and "(Y/n)" in label for style, label in fragments)
        return run_prompt(prompt, **kwargs)

    monkeypatch.setattr(cli, "run_prompt", check_prompt)
    monkeypatch.setattr(output, "create_output", DummyOutput)
    monkeypatch.setattr(cli, "_clipboard_text", lambda: copied)

    with create_pipe_input() as pipe:

        def open_text(**kwargs):
            opened.append(kwargs["message"])
            assert len(opened) <= text_prompt_count
            prompt = text(**{**kwargs, "input": pipe, "output": DummyOutput()})
            session = prompt._session

            async def copy_then_type():
                nonlocal copied
                buffer = session.default_buffer
                if already_typing:
                    buffer.insert_text(str(typed_value))
                copied = clipboard_text
                # The watcher should end the empty prompt before fallback typing.
                # Keeping the same clipboard on the second prompt tests decline.
                await sleep(0.8)
                if not buffer.text:
                    buffer.insert_text(str(typed_value))
                pipe.send_text("\r")

            session.app.pre_run_callables.append(lambda: session.app.create_background_task(copy_then_type()))
            return prompt

        def open_confirm(**kwargs):
            offered.append(kwargs["message"])
            assert len(offered) == 1 and decision is not None
            assert kwargs["default"] is True
            assert str(clipboard_value) in kwargs["message"]
            pipe.send_text(decision)
            return confirm(**kwargs, input=pipe, output=DummyOutput())

        monkeypatch.setattr(inquirer, "text", open_text)
        monkeypatch.setattr(inquirer, "confirm", open_confirm)
        assert ask() == (clipboard_value if decision == "\r" else typed_value)
    assert len(opened) == text_prompt_count
    assert bool(offered) == (decision is not None)


@pytest.mark.parametrize(("keys", "expected"), [("\r", 1), ("3\r", 3)])
def test_count_is_empty_while_typing_and_enter_uses_default(monkeypatch, keys, expected):
    from InquirerPy import inquirer
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    text = inquirer.text
    monkeypatch.setattr(cli, "_INQUIRER", True)
    with create_pipe_input() as pipe:

        def open_prompt(**kwargs):
            assert kwargs["message"] == "Number of responses"
            return text(**kwargs, input=pipe, output=DummyOutput())

        monkeypatch.setattr(inquirer, "text", open_prompt)
        pipe.send_text(keys)
        assert cli._ask_number("Number of responses", completed=True) == expected


def test_form_url_prompt_retries_empty_and_editor_links(monkeypatch, capsys):
    link = "https://docs.google.com/forms/d/e/example/viewform?usp=header"
    inputs = iter(["", "https://docs.google.com/forms/d/e/example/edit", link])
    monkeypatch.setattr(cli, "_clipboard_url", lambda: None)
    monkeypatch.setattr(cli, "_ask_text", lambda *a, **kw: next(inputs))
    assert cli._url_prompt() == link
    output = " ".join(capsys.readouterr().out.split())
    assert "Paste an HTTPS Google Forms responder URL" in output
    assert "rather than the editor link" in output
