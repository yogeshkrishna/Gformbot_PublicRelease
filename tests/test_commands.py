"""Public command contracts, using local data and mocked network boundaries."""

import copy
import importlib.util
import json
import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from gformbot import cli, generator
from gformbot.ai_draft import Draft
from gformbot.artifacts import digest
from gformbot.config import QuestionConfig, RunConfig, config_to_dict, save_config
from gformbot.state import Journal, batch_id


@pytest.fixture
def commands(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = RunConfig(
        url="https://docs.google.com/forms/d/e/fixture/viewform",
        form_title="Command fixture",
        questions=[
            QuestionConfig(1, "Choice", "radio", True, ["A", "B"], entry_id="1", item_id="11"),
            QuestionConfig(2, "Reason", "text", True, entry_id="2", item_id="22"),
        ],
        min_delay=0,
        max_delay=0,
    )
    state = SimpleNamespace(config=config, inspected=[], generated=[], filled=[], opened=[])

    def inspect(url, **kwargs):
        state.inspected.append((url, kwargs))
        inspected = copy.deepcopy(config)
        inspected.url = url
        return inspected

    def generate(config, reference=None, instructions="", **kwargs):
        state.generated.append((copy.deepcopy(config), copy.deepcopy(reference), instructions, kwargs))
        return [
            {1: "A" if index % 2 == 0 else "B", 2: f"Generated {index + 1}"} for index in range(config.count)
        ]

    def fill(config, **kwargs):
        state.filled.append((copy.deepcopy(config), copy.deepcopy(kwargs)))
        return True

    monkeypatch.setattr(cli, "_run_inspect", inspect)
    monkeypatch.setattr(cli, "_generate", generate)
    monkeypatch.setattr(cli, "_run_submit", fill)
    monkeypatch.setattr(
        cli.click, "launch", lambda filename, **kwargs: state.opened.append(Path(filename)) or 0
    )
    monkeypatch.setattr(
        cli, "_ask_confirm", lambda *a, **kw: pytest.fail("Scripted commands need no extra menu")
    )
    monkeypatch.setattr(cli, "_ask_select", lambda *a, **kw: pytest.fail("Unexpected selection menu"))
    return state


def invoke(*args):
    return CliRunner().invoke(cli.cli, list(args))


def profiles():
    return [{1: "B", 2: "First complete profile"}, {1: "A", 2: "Second complete profile"}]


def saved_plan(commands, tmp_path, *, submitted=()):
    config = copy.deepcopy(commands.config)
    config.count = 2
    path = cli._save_plan(config, profiles(), tmp_path / "saved.json", cleanup_on_success=False)
    if submitted:
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["submitted_indices"] = list(submitted)
        path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_public_help_has_only_the_streamlined_commands():
    assert set(cli.cli.commands) == {"generate", "prepare", "preview", "config", "log", "doctor", "reset"}
    result = invoke("--help")
    assert result.exit_code == 0
    assert all(name in result.output for name in ("generate", "prepare", "preview", "doctor"))
    assert result.output.startswith("Hey, need a hand?")
    assert "Type gformbot and I'll help" in result.output
    assert result.output.index("Start a new form") < result.output.index("Usage:")
    assert "Start a new form" in result.output and "Quick submit" in result.output
    assert "Continue batches" in result.output and 'gformbot generate "FORM_URL" -n 3' in result.output
    assert invoke("-h").output == result.output
    assert "--log-answers" in invoke("generate", "-h").output


def test_doctor_http_execution_reports_local_requirements():
    informational = invoke("doctor")
    assert informational.exit_code == 0
    assert "Direct HTTP" in informational.output
    assert "HTTP client" in informational.output
    strict = invoke("doctor", "--check")
    assert strict.exit_code == 0, strict.exception


def test_doctor_strict_check_requires_tls_certificates(monkeypatch):
    find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util, "find_spec", lambda name: None if name == "certifi" else find_spec(name)
    )
    result = invoke("doctor", "--check")
    assert result.exit_code == 1
    assert "TLS certificates (certifi)" in result.output


@pytest.mark.parametrize("name", ["inspect", "fill", "run", "batches", "generation"])
def test_retired_commands_are_not_public(name):
    result = invoke(name)
    assert result.exit_code == 2 and "No such command" in result.output


@pytest.mark.parametrize("name", ["generate", "prepare"])
def test_generation_commands_require_form_url(name):
    result = invoke(name)
    assert result.exit_code == 2
    message = "Missing argument" if name == "generate" else "Provide a form URL or use --resume"
    assert message in result.output


def test_generate_defaults_to_one_response_and_submission(commands):
    result = invoke("generate", commands.config.url)
    assert result.exit_code == 0, result.exception
    assert commands.generated[0][0].count == 1
    assert len(commands.filled) == 1
    assert commands.filled[0][1]["answers"] == [{1: "A", 2: "Generated 1"}]
    assert commands.filled[0][1].get("compact") is True
    assert commands.inspected[0][1].get("display") is False


def run_quick(commands, monkeypatch, count, *, guide=None, instructions=""):
    monkeypatch.setattr(cli, "_url_prompt", lambda **kwargs: commands.config.url)
    monkeypatch.setattr(cli, "_ask_number", lambda *args, **kwargs: count)
    monkeypatch.setattr(cli, "_ask_text", lambda *args, **kwargs: instructions)
    monkeypatch.setattr(cli, "_quick_reference", lambda: guide)
    cli._quick_submit()


def test_quick_submit_uses_fresh_wizard_configuration_and_sends_the_full_batch(
    commands, monkeypatch, serial_mode
):
    saved = copy.deepcopy(commands.config)
    saved.questions[0].fixed_value = "A"
    save_config(saved, cli.DEFAULT_CONFIG_NAME)

    run_quick(commands, monkeypatch, 2)
    [generation] = commands.generated
    assert generation[0].questions[0].fixed_value is None
    assert not generation[3].get("allow_partial")
    [(_, request)] = commands.filled
    assert request["answers"] == [{1: "A", 2: "Generated 1"}, {1: "B", 2: "Generated 2"}]
    assert cli.load_config(cli.DEFAULT_CONFIG_NAME).count == 2


@pytest.mark.parametrize("count", [1, 3])
def test_quick_submit_rejects_wrong_response_count(commands, monkeypatch, capsys, count):
    monkeypatch.setattr(cli, "_generate", lambda *args, **kwargs: profiles())
    run_quick(commands, monkeypatch, count)
    assert "Prepared response count does not match" in capsys.readouterr().out
    assert not commands.filled


@pytest.mark.parametrize("message", ["Q2: ", "Q2: first; Q2: second"])
def test_generation_rejects_empty_or_duplicate_observations(message):
    with pytest.raises(ValueError, match="one nonempty observation for Q2"):
        cli._media_instructions(message)


def test_interrupted_quick_submit_resumes_only_unsent_rows(commands, monkeypatch, serial_mode):
    accepted = [*profiles(), {1: "B", 2: "Third response"}]
    monkeypatch.setattr(cli, "_generate", lambda *args, **kwargs: accepted)

    def interrupted(config, *, answers, compact):
        assert answers == accepted
        assert compact is True
        config._session.start()
        config._session.before_submit(1)
        config._record_submission(1)
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_run_submit", interrupted)
    with pytest.raises(KeyboardInterrupt):
        run_quick(commands, monkeypatch, 3)

    [(_, saved)], unreadable = cli._saved_batches()
    assert unreadable == 0 and saved.answers == accepted
    assert saved.config._submitted_indices == [1]
    assert saved.config._requested_count == 3
    remaining = cli._track_plan(saved.config, saved.answers, saved.path, digest(saved.path))
    assert remaining == accepted[1:]


def _quick_draft(config):
    config = copy.deepcopy(config)
    config.count = 3
    state = {
        "strategy": "flat",
        "profiles": [{"answers": {}, "route": None, "position": 0} for _ in range(config.count)],
        "review": {"checked": [], "issues": []},
        "setup": {},
    }
    return Draft.create(config, None, "", None, state, options={"allow_partial": True})


def test_quick_submit_preserves_draft_when_responses_are_missing(commands, monkeypatch):
    from gformbot.ai import GenerationError

    draft = _quick_draft(commands.config)

    def invalid(config, *args, **kwargs):
        config._generation_draft = draft
        raise GenerationError("Prepared 2/3 responses. Response 3 is incomplete.")

    monkeypatch.setattr(cli, "_generate", invalid)
    run_quick(commands, monkeypatch, 3)
    assert Draft.read(draft.path).identity == draft.identity
    assert not commands.filled and not list(Path.cwd().glob("gformbot-responses*.json"))


def test_prepare_resume_requires_full_count_for_legacy_quick_draft(commands, monkeypatch):
    draft = _quick_draft(commands.config)
    full_batch = [*profiles(), {1: "B", 2: "Third response"}]

    def resume(config, *args, **kwargs):
        assert config.count == 3
        assert "allow_partial" not in kwargs
        config._generation_draft = kwargs["draft"]
        return full_batch

    monkeypatch.setattr(cli, "_generate", resume)
    result = invoke("prepare", "--resume", str(draft.path))
    assert result.exit_code == 0, result.exception
    assert not commands.filled and not draft.path.exists()
    (plan,) = Path.cwd().glob("gformbot-responses*.json")
    saved_config, answers = cli._load_plan(plan)
    assert saved_config.count == 3 and answers == full_batch
    assert batch_id(json.loads(plan.read_text(encoding="utf-8"))) == draft.identity


def test_quick_submit_keeps_a_plan_that_needs_manual_warning_review(commands, monkeypatch, capsys):
    def flagged(config, *args, **kwargs):
        config._quality_warnings = [{"response": 2, "question": 2, "reason": "Advisory note."}]
        return profiles()

    monkeypatch.setattr(cli, "_generate", flagged)
    run_quick(commands, monkeypatch, 2)
    assert not commands.filled
    assert list(Path.cwd().glob("gformbot-responses*.json"))
    assert "Continue batches" in capsys.readouterr().out


def test_generate_keeps_warned_plan_for_interactive_review(commands, tmp_path):
    path = saved_plan(commands, tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["quality_warnings"] = [{"response": 1, "question": 2, "reason": "Check the answer."}]
    path.write_text(json.dumps(payload), encoding="utf-8")
    result = invoke("generate", commands.config.url, "--data", str(path))
    assert result.exit_code != 0 and "AI quality warnings" in str(result.exception)
    assert not commands.filled and path.is_file()


def test_generate_passes_message_reference_and_count(commands, tmp_path):
    reference = generator.write_csv(commands.config, profiles(), tmp_path / "reference.csv")
    result = invoke(
        "generate",
        commands.config.url,
        "-n",
        "3",
        "-m",
        "University students",
        "--like",
        str(reference),
    )
    assert result.exit_code == 0, result.exception
    config, rows, message, _ = commands.generated[0]
    assert config.count == 3 and rows == profiles() and message == "University students"


def test_retired_halt_flag_is_rejected_before_execution(commands):
    result = invoke("generate", commands.config.url, "--halt")
    assert result.exit_code == 2 and "No such option" in result.output
    assert not commands.inspected and not commands.filled and not commands.generated


def test_prepare_saves_exact_json_without_filling(commands, tmp_path):
    result = invoke("prepare", commands.config.url, "-n", "2", "--message", "Short natural answers")
    assert result.exit_code == 0, result.exception
    assert not commands.filled
    plans = list(tmp_path.glob("gformbot-responses*.json"))
    assert len(plans) == 1
    config, answers = cli._load_plan(plans[0])
    assert config.count == 2 and answers == [{1: "A", 2: "Generated 1"}, {1: "B", 2: "Generated 2"}]
    assert commands.generated[0][2] == "Short natural answers"
    assert not list(tmp_path.glob("*.csv"))
    assert commands.inspected[0][1].get("display") is False
    assert json.loads(plans[0].read_text())["cleanup_on_success"] is False


@pytest.mark.parametrize("name", ["generate", "prepare"])
@pytest.mark.parametrize("source", ["--data", "--like"])
def test_public_csv_date_order(commands, tmp_path, monkeypatch, name, source):
    commands.config.questions = [QuestionConfig(1, "Date", "date", True)]
    csv = tmp_path / "dates.csv"
    csv.write_text("Date\n05/06/2028\n")
    before = csv.read_bytes()
    monkeypatch.setattr(cli, "_generate", lambda config, reference, *a, **kw: reference)
    result = invoke(name, commands.config.url, source, str(csv), "--date-order", "dmy")
    assert result.exit_code == 0, result.exception
    assert csv.read_bytes() == before
    config, rows = cli._load_plan(next(tmp_path.glob("gformbot-responses*.json")))
    assert rows == [{1: "2028-06-05"}]
    assert config.csv_date_order == "dmy"


@pytest.mark.parametrize("name", ["generate", "prepare"])
def test_explicit_date_order_overrides_matching_saved_setting(commands, tmp_path, name):
    commands.config.questions = [QuestionConfig(1, "Date", "date", True)]
    commands.config.csv_date_order = "mdy"
    save_config(commands.config, tmp_path / "gformbot_config.yaml")
    csv = tmp_path / "dates.csv"
    csv.write_text("Date\n05/06/2028\n")
    result = invoke(name, commands.config.url, "--data", str(csv), "--date-order", "dmy")
    assert result.exit_code == 0, result.exception
    _, rows = cli._load_plan(next(tmp_path.glob("gformbot-responses*.json")))
    assert rows == [{1: "2028-06-05"}]


@pytest.mark.parametrize("name", ["generate", "prepare"])
def test_ambiguous_csv_uses_saved_order_or_fails_without_guessing(commands, tmp_path, name):
    commands.config.questions = [QuestionConfig(1, "Date", "date", True)]
    csv = tmp_path / "dates.csv"
    csv.write_text("Date\n05/06/2028\n")
    result = invoke(name, commands.config.url, "--data", str(csv))
    assert result.exit_code != 0 and "ambiguous" in str(result.exception)
    assert not list(tmp_path.glob("gformbot-responses*.json"))
    commands.config.csv_date_order = "dmy"
    save_config(commands.config, tmp_path / "gformbot_config.yaml")
    result = invoke(name, commands.config.url, "--data", str(csv))
    assert result.exit_code == 0, result.exception
    _, rows = cli._load_plan(next(tmp_path.glob("gformbot-responses*.json")))
    assert rows == [{1: "2028-06-05"}]


def test_prepare_output_survives_confirmed_wizard_execution(commands, tmp_path, monkeypatch):
    assert invoke("prepare", commands.config.url).exit_code == 0
    path = next(tmp_path.glob("gformbot-responses*.json"))
    config, rows = cli._load_plan(path)
    identity = batch_id(json.loads(path.read_text()))
    monkeypatch.setattr(cli, "_next_action", lambda *a, **kw: "submit")

    def confirmed(config, **kwargs):
        config._record_submission(1)
        return True

    monkeypatch.setattr(cli, "_run_submit", confirmed)
    cli._manage_batch(config, rows, path)
    payload = json.loads(path.read_text())
    assert payload["submitted_indices"] == [1]
    assert payload["batch_id"] == identity and payload["cleanup_on_success"] is False
    assert cli._load_plan(path)[0]._submitted_indices == [1]


@pytest.mark.parametrize("name", ["generate", "prepare"])
def test_default_count_uses_matching_saved_config(commands, tmp_path, name):
    config = copy.deepcopy(commands.config)
    config.count = 4
    save_config(config, tmp_path / "gformbot_config.yaml")
    result = invoke(name, config.url)
    assert result.exit_code == 0, result.exception
    assert commands.generated[0][0].count == 4


def test_different_form_does_not_inherit_saved_count(commands, tmp_path):
    config = copy.deepcopy(commands.config)
    config.count = 4
    save_config(config, tmp_path / "gformbot_config.yaml")
    result = invoke("prepare", config.url.replace("fixture", "other"))
    assert result.exit_code == 0, result.exception
    assert commands.generated[0][0].count == 1


@pytest.mark.parametrize("name", ["generate", "prepare"])
def test_csv_data_uses_ordered_complete_profiles_without_ai(commands, tmp_path, name):
    path = generator.write_csv(commands.config, profiles(), tmp_path / "my data.csv")
    original = path.read_bytes()
    result = invoke(name, commands.config.url, "--data", str(path), "-n", "2")
    assert result.exit_code == 0, result.exception
    assert not commands.generated and path.read_bytes() == original
    if name == "generate":
        assert commands.filled[0][1]["answers"] == profiles()
    else:
        plan = next(tmp_path.glob("gformbot-responses*.json"))
        assert cli._load_plan(plan)[1] == profiles()


def test_csv_data_never_repeats_rows_to_meet_excess_count(commands, tmp_path):
    path = generator.write_csv(commands.config, profiles(), tmp_path / "data.csv")
    result = invoke("generate", commands.config.url, "--data", str(path), "-n", "3")
    assert result.exit_code != 0 and not commands.generated and not commands.filled


@pytest.mark.parametrize("name", ["generate", "prepare"])
@pytest.mark.parametrize("submitted", [[], [1]])
def test_json_data_preserves_exact_pending_profiles_without_ai(commands, tmp_path, name, submitted):
    path = saved_plan(commands, tmp_path, submitted=submitted)
    pending = [row for index, row in enumerate(profiles(), 1) if index not in submitted]
    result = invoke(name, commands.config.url, "--data", str(path))
    assert result.exit_code == 0, result.exception
    assert not commands.generated
    if name == "generate":
        assert commands.filled[0][0].count == len(pending)
        assert commands.filled[0][1]["answers"] == pending
    else:
        restored, rows = cli._load_plan(path)
        remaining = [row for index, row in enumerate(rows, 1) if index not in restored._submitted_indices]
        assert remaining == pending
        assert not commands.filled


@pytest.mark.parametrize("configured", [False, True])
@pytest.mark.parametrize("embedded", ["absolute", "relative", "invalid"])
def test_imported_plan_uses_local_activity_path(commands, tmp_path, monkeypatch, configured, embedded):
    from gformbot.logger import log_result

    path = saved_plan(commands, tmp_path)
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    path = path.rename(downloads / path.name)
    payload = json.loads(path.read_bytes())
    foreign_log = downloads / "foreign.csv"
    payload["config"]["run_settings"]["log_file"] = {
        "absolute": str(foreign_log),
        "relative": foreign_log.name,
        "invalid": None,
    }[embedded]
    path.write_text(json.dumps(payload), encoding="utf-8")

    if configured:
        config = copy.deepcopy(commands.config)
        config.log_file = "my-activity.csv"
        save_config(config, cli.DEFAULT_CONFIG_NAME)

    preview, _ = cli._load_plan(path)
    assert Path(preview.log_file).absolute() == tmp_path / "gformbot-runs.csv"
    submit = cli._run_submit

    def record(config, **options):
        log_result(config.log_file, 1, None, True, "Synthetic confirmation")
        return submit(config, **options)

    monkeypatch.setattr(cli, "_run_submit", record)
    result = invoke("generate", commands.config.url, "--data", str(path))
    assert result.exit_code == 0, result.exception
    expected = tmp_path / ("my-activity.csv" if configured else "gformbot-runs.csv")
    [(used, _)] = commands.filled
    assert Path(used.log_file).absolute() == expected
    assert Path(cli.load_config(cli.DEFAULT_CONFIG_NAME).log_file) == expected
    assert "Synthetic confirmation" in expected.read_text(encoding="utf-8")
    assert not foreign_log.exists() and not (tmp_path / foreign_log.name).exists()


def test_continue_batch_keeps_matching_local_log_path(commands, tmp_path, monkeypatch):
    path = saved_plan(commands, tmp_path)
    config, answers = cli._load_plan(path)
    local = copy.deepcopy(commands.config)
    local.log_file = "local-activity.csv"
    save_config(local, cli.DEFAULT_CONFIG_NAME)
    monkeypatch.setattr(cli, "_select_saved_preview", lambda: cli.SavedPreview(path, config, answers))
    destinations = []
    monkeypatch.setattr(cli, "_manage_batch", lambda config, *args: destinations.append(config.log_file))
    cli._resume_batch()
    assert destinations == [str(tmp_path / "local-activity.csv")]


def test_interrupted_explicit_plan_returns_to_continue_batches_after_clearing(
    commands, tmp_path, monkeypatch
):
    from gformbot.local_cleanup import clear_batches

    path = saved_plan(commands, tmp_path)
    payload = json.loads(path.read_bytes())
    payload.pop("owner_path")
    payload["cleanup_on_success"] = True
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert clear_batches() == (0, 0, 1)
    assert cli._saved_batches() == ([], 0)

    def interrupted(config, **kwargs):
        config._record_submission(1)
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_run_submit", interrupted)
    assert invoke("generate", commands.config.url, "--data", str(path)).exit_code != 0
    [(_, saved)], unreadable = cli._saved_batches()
    assert unreadable == 0 and saved.path == path
    assert saved.config._submitted_indices == [1]
    assert clear_batches() == (0, 0, 1) and path.is_file()


@pytest.mark.parametrize("outcome", ["attempted", "reviewing", "uncertain"])
def test_uncertain_saved_submission_stops_without_menu_even_in_a_terminal(
    commands, tmp_path, monkeypatch, outcome
):
    path = saved_plan(commands, tmp_path)
    original = path.read_bytes()
    payload = json.loads(original)
    journal = Journal(batch_id(payload))
    journal.set(1, outcome)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    result = invoke("generate", commands.config.url, "--data", str(path))
    assert result.exit_code != 0
    assert "uncertain" in str(result.exception).lower()
    assert not commands.generated and not commands.filled
    assert path.read_bytes() == original and journal.states()[1] == outcome


def test_json_data_rejects_count_override_that_would_change_pending_rows(commands, tmp_path):
    path = saved_plan(commands, tmp_path, submitted=[1])
    result = invoke("generate", commands.config.url, "--data", str(path), "-n", "2")
    assert result.exit_code != 0 and not commands.generated and not commands.filled


def test_completed_json_data_cannot_be_submitted_again(commands, tmp_path):
    path = saved_plan(commands, tmp_path, submitted=[1, 2])
    result = invoke("generate", commands.config.url, "--data", str(path))
    assert result.exit_code != 0 and not commands.generated and not commands.filled


def test_json_data_for_different_form_is_rejected(commands, tmp_path):
    path = saved_plan(commands, tmp_path)
    result = invoke("generate", commands.config.url.replace("fixture", "other"), "--data", str(path))
    assert result.exit_code != 0 and not commands.generated and not commands.filled


@pytest.mark.parametrize("name", ["generate", "prepare"])
@pytest.mark.parametrize("extra", [["--like"], ["-m", "Regenerate these answers"]])
def test_data_rejects_ai_options_before_inspection(commands, tmp_path, name, extra):
    path = generator.write_csv(commands.config, profiles(), tmp_path / "data.csv")
    args = extra + ([str(path)] if extra == ["--like"] else [])
    result = invoke(name, commands.config.url, "--data", str(path), *args)
    assert result.exit_code != 0
    assert not commands.inspected and not commands.generated and not commands.filled


@pytest.mark.parametrize("count", ["0", "501", "-1", "abc"])
def test_invalid_count_is_rejected_before_work(commands, count):
    result = invoke("generate", commands.config.url, "-n", count)
    assert result.exit_code == 2 and not commands.inspected


@pytest.mark.parametrize(
    "flags",
    [
        ["--submit"],
        ["--yes"],
        ["--output", "answers.csv"],
        ["--reference", "reference.csv"],
        ["--instructions", "answer naturally"],
        ["--checkpoint", "checkpoint.json"],
    ],
)
def test_legacy_generation_flags_are_not_public(commands, flags):
    result = invoke("generate", commands.config.url, *flags)
    assert result.exit_code == 2 and not commands.inspected


def test_prepare_does_not_offer_halt(commands):
    result = invoke("prepare", commands.config.url, "--halt")
    assert result.exit_code == 2 and not commands.inspected


@pytest.mark.parametrize("name", ["generate", "prepare"])
def test_reference_requires_csv_file(commands, tmp_path, name):
    path = saved_plan(commands, tmp_path)
    result = invoke(name, commands.config.url, "--like", str(path))
    assert result.exit_code != 0 and not commands.generated and not commands.filled


def test_data_rejects_unrecognized_file_type(commands, tmp_path):
    path = tmp_path / "answers.txt"
    path.write_text("unrecognized input", encoding="utf-8")
    result = invoke("generate", commands.config.url, "--data", str(path))
    assert result.exit_code != 0 and not commands.generated and not commands.filled


def test_plan_save_failure_stops_before_filling(commands, monkeypatch):
    monkeypatch.setattr(cli, "_save_plan", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
    result = invoke("generate", commands.config.url)
    assert result.exit_code != 0 and not commands.filled


def test_preview_explicit_plan_opens_default_app_without_execution(commands, tmp_path):
    path = saved_plan(commands, tmp_path)
    result = invoke("preview", str(path))
    assert result.exit_code == 0, result.exception
    assert [p.resolve() for p in commands.opened] == [path.resolve()]
    assert not commands.inspected and not commands.generated and not commands.filled


def test_preview_refuses_non_plan_json(commands, tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("{}", encoding="utf-8")
    result = invoke("preview", str(path))
    assert result.exit_code != 0 and "Unknown response plan format" in str(result.exception)
    assert not commands.opened


def test_config_refuses_conflicting_actions():
    result = invoke("config", "--show", "--edit")
    assert result.exit_code == 2 and "Choose either --show or --edit" in result.output


def test_config_reset_confirms_and_removes_settings(commands, tmp_path):
    path = tmp_path / "gformbot_config.yaml"
    save_config(commands.config, path)
    result = CliRunner().invoke(cli.cli, ["config", "--reset"], input="n\n")
    assert result.exit_code == 0 and path.is_file()
    assert invoke("config", "--reset", "--yes").exit_code == 0
    assert not path.exists()

    custom = tmp_path / "different form.yaml"
    unrelated = tmp_path / "notes.yaml"
    save_config(commands.config, custom)
    unrelated.write_text("notes: keep this\n", encoding="utf-8")
    assert invoke("config", "--reset", "--yes", str(custom)).exit_code == 0
    assert not custom.exists() and unrelated.is_file()
    assert invoke("config", "--reset", "--yes", str(custom)).exit_code == 0


def test_generate_defaults_to_parallel_and_respects_saved_mode_and_overrides(commands, monkeypatch):
    modes = []
    monkeypatch.setattr(cli, "_run_submit", lambda *a, **kw: modes.append(cli._parallel_enabled()) or True)
    for flags in ([], ["--serial"], []):
        result = invoke("generate", commands.config.url, *flags)
        assert result.exit_code == 0, result.exception
    monkeypatch.setattr(cli, "_ask_select", lambda *a, **kw: "serial")
    cli._submission_mode()
    for flags in ([], ["--parallel"], []):
        result = invoke("generate", commands.config.url, *flags)
        assert result.exit_code == 0, result.exception
    assert modes == [True, False, True, False, True, False]


def test_log_clear_preserves_recovery_and_other_logs(commands):
    from gformbot.logger import log_result

    path = saved_plan(commands, Path.cwd())
    identity = batch_id(json.loads(path.read_text(encoding="utf-8")))
    journal = Journal(identity)
    journal.set(1, "confirmed")
    journal.set(2, "uncertain")
    for filename in ("gformbot-runs.csv", "other.csv"):
        log_result(filename, 1, {2: "Test response detail"}, True, "Submitted", batch_id=identity)
    assert invoke("log", "--clear", "--yes").exit_code == 0
    assert not Path("gformbot-runs.csv").exists()
    assert Path("other.csv").exists()
    assert journal.states() == {1: "confirmed", 2: "uncertain"}
    assert invoke("log", "--clear", "--yes", "other.csv").exit_code == 0
    assert not Path("other.csv").exists()
    empty = invoke("log", "--clear", "--yes", "other.csv")
    assert empty.exit_code == 0 and "No activity to clear" in empty.output


def test_full_reset_restores_defaults_and_keeps_imports_exports_and_recovery(commands, tmp_path, serial_mode):
    from gformbot.logger import log_result

    owned = cli._save_plan(commands.config, [{1: "A", 2: "Generated answer"}])
    export = saved_plan(commands, tmp_path)
    imported = tmp_path / "incoming.csv"
    imported.write_text("Choice,Reason\nA,An input\n", encoding="utf-8")
    journal = Journal(batch_id(json.loads(owned.read_text(encoding="utf-8"))))
    journal.set(1, "uncertain")
    config = Path("gformbot_config.yaml")
    save_config(commands.config, config)
    log_result("gformbot-runs.csv", 1, None, False, "Needs checking", uncertain=True)
    cancelled = CliRunner().invoke(cli.cli, ["reset"], input="n\n")
    assert cancelled.exit_code == 0 and owned.exists() and not cli._saved_parallel_mode()
    result = invoke("reset", "--yes")
    assert result.exit_code == 0, result.exception
    assert not owned.exists() and not config.exists() and not Path("gformbot-runs.csv").exists()
    assert cli._saved_parallel_mode()
    assert export.exists() and imported.exists()
    assert journal.states() == {1: "uncertain"}
    assert invoke("reset", "--yes").exit_code == 0


def test_reset_removes_malformed_preferences_and_restores_the_actual_default(commands):
    from gformbot import previews

    state = previews.index_path().parent
    state.mkdir()
    paths = [state / name for name in ("submission-mode.json", "api-profile.json")]
    for path in paths:
        path.write_text("{broken", encoding="utf-8")
    assert not cli._saved_parallel_mode()
    result = invoke("reset", "--yes")
    assert result.exit_code == 0, result.output
    assert not any(path.exists() for path in paths)
    assert cli._saved_parallel_mode()


def test_reset_clears_remaining_data_and_reports_failed_cleanup(commands, tmp_path, monkeypatch, capsys):
    from gformbot import logger, previews

    path = cli._save_plan(commands.config, [{1: "A", 2: "Generated answer"}])
    config = tmp_path / cli.DEFAULT_CONFIG_NAME
    save_config(commands.config, config)
    state = previews.index_path().parent
    blocked = state / "api-profile.json"
    mode = state / "submission-mode.json"
    blocked.write_text("{broken", encoding="utf-8")
    mode.write_text('{"mode":"serial"}', encoding="utf-8")
    unlink = type(blocked).unlink

    def fail_one(candidate, *args, **kwargs):
        if candidate == blocked:
            raise PermissionError("test preference permission failure")
        return unlink(candidate, *args, **kwargs)

    def unavailable(*args):
        raise ValueError("test activity index failure")

    monkeypatch.setattr(type(blocked), "unlink", fail_one)
    monkeypatch.setattr(logger, "clear_all_activity", unavailable)
    result = invoke("reset", "--yes")
    assert result.exit_code == 1
    output = result.output + capsys.readouterr().out
    assert "test activity index failure" in output
    assert "api-profile.json" in "".join(output.splitlines())
    assert "Reset was incomplete" in output
    assert blocked.exists()
    assert not path.exists() and not config.exists() and not mode.exists()


def test_recent_activity_shows_uncertainty_and_hides_answers_by_default(commands):
    from gformbot.logger import log_result

    log_result(
        "gformbot-runs.csv",
        1,
        {2: "Test response detail"},
        False,
        "Confirmation page unavailable",
        form_title="Command fixture",
        uncertain=True,
    )
    summary = invoke("log")
    assert summary.exit_code == 0, summary.exception
    assert "Needs checking" in summary.output
    assert "Test response detail" not in summary.output
    detail = invoke("log", "--details")
    assert detail.exit_code == 0, detail.exception
    assert "Test response detail" in detail.output


def test_preview_without_saved_files_returns_without_menu(commands):
    result = invoke("preview")
    assert result.exit_code == 0, result.exception
    assert not commands.opened and not commands.inspected and not commands.filled


def test_preview_lists_response_plans_and_ignores_old_ai_jobs(commands, tmp_path, monkeypatch):
    old = saved_plan(commands, tmp_path)
    payload = json.loads(old.read_text())
    payload["created_at"] = "2026-10-20T10:00:00+00:00"
    old.write_text(json.dumps(payload), encoding="utf-8")
    done = tmp_path / "completed.json"
    completed = {**payload, "submitted_indices": [1, 2]}
    done.write_text(json.dumps(completed), encoding="utf-8")
    job = tmp_path / "gformbot-generation-new.json"
    job.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "kind": "gformbot-generation",
                "context_date": "2026-10-22",
                "responses": [{"1": "A", "2": "Already generated"}, None],
                "request": {"config": config_to_dict(commands.config), "count": 2},
            }
        ),
        encoding="utf-8",
    )
    old_time = datetime.fromisoformat(payload["created_at"]).timestamp()
    os.utime(old, (old_time, old_time))
    os.utime(job, (old_time + 172_800, old_time + 172_800))
    seen = []

    def select(message, choices, **kwargs):
        seen.extend(choices)
        selected = next(choice for choice in choices if old.name in choice.name)
        return selected.value

    monkeypatch.setattr(cli, "_ask_select", select)
    result = invoke("preview")
    assert result.exit_code == 0, result.exception
    labels = [choice.name for choice in seen]
    assert any(old.name in name for name in labels)
    assert all(job.name not in name for name in labels)
    assert all(done.name not in name for name in labels)
    assert [p.resolve() for p in commands.opened] == [old.resolve()]
    assert not commands.inspected and not commands.generated and not commands.filled


@pytest.mark.parametrize("source", ["--data", "--like"])
def test_new_csv_does_not_inherit_another_files_column_mapping(commands, tmp_path, source):
    previous = copy.deepcopy(commands.config)
    previous.pool_file = str(tmp_path / "old.csv")
    previous.pool_column_map = {1: "Old choice column", 2: "Old written column"}
    previous.questions[0].pool_column = "Old choice column"
    save_config(previous, tmp_path / "gformbot_config.yaml")
    path = generator.write_csv(commands.config, profiles(), tmp_path / "new.csv")
    result = invoke("prepare", commands.config.url, source, str(path))
    assert result.exit_code == 0, result.exception
    if source == "--data":
        assert not commands.generated
        plan = next(tmp_path.glob("gformbot-responses*.json"))
        assert cli._load_plan(plan)[1] == profiles()[:1]
    else:
        assert commands.generated[0][1] == profiles()


def test_saved_defaults_keep_freshly_read_form_instructions(commands, tmp_path):
    previous = copy.deepcopy(commands.config)
    previous.instructions = [
        {"page": 1, "before_question": 1, "title": "Old instructions", "description": ""}
    ]
    save_config(previous, tmp_path / "gformbot_config.yaml")
    commands.config.instructions = [
        {"page": 1, "before_question": 1, "title": "New instructions", "description": ""}
    ]
    result = invoke("prepare", commands.config.url)
    assert result.exit_code == 0, result.exception
    assert commands.generated[0][0].instructions == commands.config.instructions


def test_json_input_with_changed_instructions_stops_before_execution(commands, tmp_path):
    path = saved_plan(commands, tmp_path)
    commands.config.instructions = [
        {"page": 1, "before_question": 1, "title": "Changed instructions", "description": ""}
    ]
    result = invoke("generate", commands.config.url, "--data", str(path))
    assert result.exit_code != 0 and "instructions have changed" in str(result.exception)
    assert not commands.filled and not commands.generated


@pytest.mark.parametrize("review", ["local", "linked", "invalid", "interrupted"])
def test_parallel_quick_warms_once_near_the_end_of_validation(commands, monkeypatch, review):
    from gformbot import submission_wave

    events = []
    validated = []
    original_validate = generator.validate_answer

    def generate(config, *args, review_progress=None, **kwargs):
        if review in {"linked", "interrupted"}:
            assert review_progress is not None
            review_progress(8, 10)
            assert not events
            review_progress(9, 10)
            assert events == [("warm", 0)]
            if review == "interrupted":
                raise KeyboardInterrupt
            review_progress(10, 10)
        return [
            {1: "A", 2: "" if review == "invalid" and index == 9 else f"Answer {index}"}
            for index in range(10)
        ]

    def validate(*args, **kwargs):
        answer = original_validate(*args, **kwargs)
        validated.append(answer)
        return answer

    class Warmup:
        def __init__(self, config, count, *, quick):
            assert quick and count == config.count == 10
            events.append(("warm", len(validated)))

        def close(self):
            events.append(("close", len(validated)))

    def submit(config, answers, path, *, automatic, preview):
        assert automatic and isinstance(preview, Warmup) and path.is_file()
        assert answers == validated and len(answers) == 10
        events.append(("submit", len(validated)))

    monkeypatch.setattr(cli, "_generate", generate)
    monkeypatch.setattr(cli, "_submit_wizard_plan", submit)
    monkeypatch.setattr(generator, "validate_answer", validate)
    monkeypatch.setattr(submission_wave, "SubmissionWarmup", Warmup)

    with cli.click.Context(cli.cli) as ctx:
        ctx.meta[cli._PARALLEL_SUBMISSION] = True
        if review == "interrupted":
            with pytest.raises(KeyboardInterrupt):
                run_quick(commands, monkeypatch, 10)
            assert events == [("warm", 0), ("close", 0)]
            assert not list(Path.cwd().glob("gformbot-responses*.json"))
            return
        run_quick(commands, monkeypatch, 10)

    if review == "invalid":
        assert events == [("warm", 9), ("close", 9)]
        assert not list(Path.cwd().glob("gformbot-responses*.json"))
    else:
        assert events == [("warm", 0 if review == "linked" else 9), ("submit", 10), ("close", 10)]
