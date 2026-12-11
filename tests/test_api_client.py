"""Exercise the opt-in client and preserve the release's batch orchestration."""

import json
from io import BytesIO

import pytest
from click.testing import CliRunner

from gformbot import api_catalog, api_client, chatgpt_http, cli, previews
from gformbot.ai_draft import Draft
from gformbot.api_key import ApiKey
from gformbot.api_options import ApiOptions
from gformbot.config import QuestionConfig, RunConfig

TOKEN = "synthetic-key-" + "x" * 32
PROFILE = ApiOptions("openai", "model-from-my-account", reasoning="high")
MESSAGES = [{"role": "system", "content": "Produce JSONL."}, {"role": "user", "content": "Test form."}]


class Response(BytesIO):
    def __init__(self, data, status):
        super().__init__(json.dumps(data).encode())
        self.status = status

    def release_conn(self):
        pass


@pytest.fixture
def stub_pool(monkeypatch):
    class Pool:
        def __init__(self, **options):
            assert options["cert_reqs"] == "CERT_REQUIRED"

        def request(self, method, url, **details):
            requests.append((method, url, details))
            return handler(method, url, **details)

        def clear(self):
            pass

    requests = []
    handler = None

    def configure(function):
        nonlocal handler
        handler = function
        return requests

    monkeypatch.setattr(api_client.urllib3, "PoolManager", Pool)
    return configure


def response(text):
    return Response(
        {
            "status": "completed",
            "output": [
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}
            ],
        },
        200,
    )


@pytest.mark.parametrize("status", [302, 401, 429, 503])
def test_api_never_redirects_retries_or_prints_error_bodies(stub_pool, status):
    requests = stub_pool(lambda *a, **kw: Response({"error": TOKEN}, status))
    client = api_client.Client(PROFILE, ApiKey(TOKEN))
    with pytest.raises(chatgpt_http.ChatHTTPError) as failure:
        client.ask(MESSAGES)
    assert failure.value.status == status and not failure.value.retryable
    assert TOKEN not in str(failure.value)
    ((method, url, details),) = requests
    assert (method, url) == ("POST", "https://api.openai.com/v1/responses")
    assert details["redirect"] is details["retries"] is False
    assert details["decode_content"] is False
    assert details["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert TOKEN.encode() not in details["body"]


def test_escaped_key_in_model_output_is_rejected(stub_pool):
    escaped = "".join(f"\\u{ord(character):04x}" for character in TOKEN)
    stub_pool(lambda *a, **kw: response('{"profile_id":1,"answers":{"1":"' + escaped + '"}}'))
    with pytest.raises(ValueError, match="API key appeared") as failure:
        api_client.Client(PROFILE, ApiKey(TOKEN)).ask(MESSAGES)
    assert TOKEN not in str(failure.value)


def _form(count=1):
    return RunConfig(
        "https://docs.google.com/forms/d/e/api-test/viewform",
        "Orders",
        count=count,
        questions=[QuestionConfig(1, "Order code", "text", True)],
    )


@pytest.fixture
def generation_workspace(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(previews, "index_path", lambda: tmp_path / "state" / "previews.json")


def test_api_mode_uses_the_release_batch_limits_and_validation(generation_workspace, stub_pool, monkeypatch):
    monkeypatch.setattr(chatgpt_http, "Client", lambda **kw: pytest.fail("Guest service was selected"))
    groups = []

    def reply(_method, _url, *, body, **_options):
        data = json.loads(body)
        assert data["model"] == PROFILE.model
        ids = json.loads(data["input"][-1]["content"])["profile_numbers"]
        groups.append(ids)
        return response("\n".join(json.dumps({"profile_id": i, "answers": {"1": f"order-{i}"}}) for i in ids))

    stub_pool(reply)
    with cli.click.Context(cli.cli) as ctx:
        ctx.meta[cli._API_SETTINGS] = PROFILE, ApiKey(TOKEN)
        answers = cli._generate(_form(25))
    assert groups == [list(range(1, 21)), list(range(21, 26))]
    assert answers == [{1: f"order-{i}"} for i in range(1, 26)]


def test_failed_api_draft_cannot_use_another_endpoints_key(generation_workspace, stub_pool, tmp_path):
    profile = ApiOptions("custom", "test-model", endpoint="https://one.example.test/v1/chat/completions")
    other = ApiOptions("custom", "test-model", endpoint="https://two.example.test/v1/chat/completions")
    requests = stub_pool(lambda *a, **kw: Response({}, 429))
    config = _form()
    with cli.click.Context(cli.cli) as ctx:
        ctx.meta[cli._API_SETTINGS] = profile, ApiKey(TOKEN)
        with pytest.raises(ValueError, match="limited this request"):
            cli._generate(config)
    (path,) = tmp_path.glob("state/ai-drafts/*.json")
    original = path.read_text(encoding="utf-8")
    assert TOKEN not in original
    assert json.loads(original)["version"] == 3
    assert Draft.read(path).options["api"] == profile.to_dict()

    with cli.click.Context(cli.cli) as ctx:
        ctx.meta[cli._API_SETTINGS] = other, ApiKey(TOKEN)
        with pytest.raises(ValueError, match="its original .* endpoint"):
            cli._generate(config, draft=Draft.read(path))
    assert len(requests) == 1
    assert path.read_text(encoding="utf-8") == original

    def recover(_method, url, *, body, **_details):
        assert url == profile.url
        assert json.loads(body)["model"] == profile.model
        return Response(
            {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": '{"profile_id":1,"answers":{"1":"recovered"}}'},
                    }
                ]
            },
            200,
        )

    stub_pool(recover)
    with cli.click.Context(cli.cli) as ctx:
        ctx.meta[cli._API_SETTINGS] = ApiOptions("custom", "new-model", endpoint=profile.url), ApiKey(TOKEN)
        assert cli._generate(config, draft=Draft.read(path)) == [{1: "recovered"}]
    assert len(requests) == 2
    assert TOKEN not in path.read_text(encoding="utf-8")


def test_pasted_key_cannot_enter_a_draft(generation_workspace, stub_pool, tmp_path):
    stub_pool(lambda *a, **kw: pytest.fail("Made a request with the key in the instructions"))
    with cli.click.Context(cli.cli) as ctx:
        ctx.meta[cli._API_SETTINGS] = PROFILE, ApiKey(TOKEN)
        with pytest.raises(ValueError, match="API key appeared"):
            cli._generate(_form(), instructions=TOKEN)
    assert not list(tmp_path.rglob("*.json"))


def test_pasted_key_in_legacy_guest_draft_never_reaches_guest_provider(generation_workspace, monkeypatch):
    config = _form()
    state = {"profiles": [{"answers": {}, "position": 0, "route": None}]}
    draft = Draft.create(config, None, TOKEN, None, state)
    monkeypatch.setattr(
        chatgpt_http, "Client", lambda **kw: pytest.fail("Opened a guest client for this draft")
    )
    with cli.click.Context(cli.cli) as ctx:
        ctx.meta[cli._API_SETTINGS] = PROFILE, ApiKey(TOKEN)
        with pytest.raises(ValueError, match="API key appeared"):
            cli._generate(config, instructions=draft.instructions, draft=draft)


@pytest.mark.parametrize("confirm", [False, True])
def test_custom_api_setup_retries_each_field_and_confirms_destination(monkeypatch, capsys, confirm):
    endpoint = "https://models.example.test/v1/chat/completions"
    fields = iter(
        [
            ("Full HTTPS", "popp"),
            ("Full HTTPS", endpoint),
            ("Model ID", "not a model"),
            ("Model ID", "new/test-model"),
            ("Reasoning level", "plplplpp"),
            ("Reasoning level", "HIGH"),
        ]
    )
    events = []

    def text(prompt, default):
        expected, value = next(fields)
        assert prompt.startswith(expected)
        return value

    def consent(prompt):
        assert "models.example.test" in prompt
        events.append("consent")
        return confirm

    def key(previous):
        assert previous is None
        events.append("key")
        return ApiKey(TOKEN)

    def select(message, options, **_):
        if message == "API provider":
            return "custom"
        if message == "Model":
            return next(option.value for option in options if option.name == "Enter a model ID manually")
        assert message == "Reasoning level"
        return "advanced"

    monkeypatch.setattr(cli, "_ask_select", select)
    monkeypatch.setattr(cli, "_ask_text", text)
    monkeypatch.setattr(cli, "_ask_confirm", consent)
    monkeypatch.setattr(cli, "_read_api_key", key)
    monkeypatch.setattr(api_catalog, "discover_models", lambda *args: {})
    monkeypatch.setattr(api_catalog, "reasoning_levels", lambda *args: ())
    result = cli._choose_api(None, None)
    assert events == (["consent", "key"] if confirm else ["consent"])
    if confirm:
        assert result[0] == ApiOptions("custom", "new/test-model", "high", endpoint)
    else:
        assert result is None
    output = capsys.readouterr().out
    assert "Enter a full HTTPS API endpoint" in output
    if confirm:
        assert "Enter a valid model" in output
        assert "Enter a reasoning level such as" in output
    assert TOKEN not in output


def test_api_setup_discovers_models_after_hidden_key_and_preselects_recommendation(monkeypatch, capsys):
    key = ApiKey(TOKEN)
    models = {"fixture/recommended": ("low", "medium", "high"), "fixture/other": ()}
    recommended = next(iter(models))
    events = []

    def read_key(previous):
        assert previous is None
        events.append("key")
        return key

    def discover(provider, endpoint, supplied):
        assert (provider, endpoint, supplied) == ("openai", "", key)
        output = capsys.readouterr().out
        assert "Checking available models..." in output and TOKEN not in output
        events.append("catalog")
        return models

    def select(message, options, default=None):
        events.append(message)
        match message:
            case "API provider":
                return "openai"
            case "Model":
                assert [option.value for option in options[:2]] == list(models)
                assert "(recommended)" in options[0].name
                assert default == recommended
                return default
            case "Reasoning level":
                output = capsys.readouterr().out
                assert "Checking available reasoning levels..." in output and TOKEN not in output
                assert [option.value for option in options[:4]] == ["default", "low", "medium", "high"]
                assert default == "default"
                return "medium"
        pytest.fail(f"Unexpected menu: {message}")

    monkeypatch.setattr(cli, "_read_api_key", read_key)
    monkeypatch.setattr(cli, "_ask_select", select)
    monkeypatch.setattr(api_catalog, "discover_models", discover)
    monkeypatch.setattr(
        api_catalog, "reasoning_levels", lambda *args: pytest.fail("Catalog levels should be used.")
    )

    assert cli._choose_api(None, None) == (ApiOptions("openai", recommended, "medium"), key)
    assert events == ["API provider", "key", "catalog", "Model", "Reasoning level"]
    assert TOKEN not in capsys.readouterr().out


@pytest.mark.parametrize("status", [401, 503])
def test_api_setup_handles_catalog_failures_without_sending_a_generation_request(monkeypatch, status):
    key = ApiKey(TOKEN)

    def discover(*args):
        raise api_catalog.CatalogError("Catalog request failed.", status=status)

    def select(message, options, **_):
        if message == "API provider":
            return "openai"
        assert message == "Reasoning level" and status == 503
        return "default"

    def field(*_):
        assert status == 503
        return "fixture/manual-model"

    monkeypatch.setattr(cli, "_read_api_key", lambda _: key)
    monkeypatch.setattr(cli, "_ask_select", select)
    monkeypatch.setattr(cli, "_ask_text", field)
    monkeypatch.setattr(api_catalog, "discover_models", discover)
    monkeypatch.setattr(api_catalog, "reasoning_levels", lambda *args: ())

    result = cli._choose_api(None, None)
    assert result == ((ApiOptions("openai", "fixture/manual-model"), key) if status == 503 else None)


def test_doctor_starts_with_builtin_generation(generation_workspace):
    result = CliRunner().invoke(cli.cli, ["doctor", "--check"])
    assert result.exit_code == 0, result.output
    assert "ChatGPT guest" in result.output and "API key" in result.output and "None" in result.output


def test_check_setup_replaces_the_session_key_and_starts_fresh_next_time(monkeypatch, tmp_path):
    first_key, new_key = ApiKey(TOKEN), ApiKey(TOKEN + "-replacement")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_wizard", cli._check_setup)
    attempts = iter([(None, first_key), (first_key, new_key), (None, None)])

    def enter_key(existing):
        expected, replacement = next(attempts)
        assert existing is expected
        return replacement

    monkeypatch.setattr(cli, "_read_api_key", enter_key)
    discovered_with = []

    def discover(provider, endpoint, key):
        assert provider == PROFILE.provider and endpoint == ""
        discovered_with.append(key)
        return {PROFILE.model: ("high",)}

    monkeypatch.setattr(api_catalog, "discover_models", discover)

    choices = iter(
        [
            ("Check setup", "api", (None, None)),
            ("API provider", PROFILE.provider, (None, None)),
            ("Model", PROFILE.model, (None, None)),
            ("Reasoning level", PROFILE.reasoning, (None, None)),
            ("Check setup", "api", (PROFILE, first_key)),
            ("API provider", PROFILE.provider, (PROFILE, first_key)),
            ("Model", PROFILE.model, (PROFILE, first_key)),
            ("Reasoning level", PROFILE.reasoning, (PROFILE, first_key)),
            ("Check setup", "api", (PROFILE, new_key)),
            ("API provider", "anthropic", (PROFILE, new_key)),
            ("Check setup", "back", (PROFILE, new_key)),
            ("Check setup", "back", (None, None)),
        ]
    )

    def select(message, options, **kwargs):
        expected, value, active = next(choices)
        assert message == expected
        assert cli._api_settings() == active
        if message == "Check setup":
            assert [option.value for option in options] == [
                "submission",
                "api",
                *(["guest"] if active[0] else []),
                "back",
            ]
            if active[0] is None:
                assert options[1].name == "Connect an AI provider"
        return value

    monkeypatch.setattr(cli, "_ask_select", select)
    runner = CliRunner()
    changed = runner.invoke(cli.cli)
    assert changed.exit_code == 0, changed.exception
    assert "Set (this session)" in changed.output
    reopened = runner.invoke(cli.cli)
    assert reopened.exit_code == 0, reopened.exception
    assert "ChatGPT guest" in reopened.output and "Set (this session)" not in reopened.output
    assert discovered_with == [first_key, new_key]
    assert TOKEN not in changed.output + reopened.output
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("provider", "host", "confirm"),
    [
        ("openai", None, True),
        ("custom", "another.example.test", False),
        ("custom", "another.example.test", True),
        ("custom", "custom.example.test", True),
    ],
)
def test_key_can_be_kept_only_for_the_same_credential_scope(monkeypatch, provider, host, confirm):
    current = ApiOptions("custom", "old-model", endpoint="https://custom.example.test/v1/chat/completions")
    selected = ApiOptions(
        provider, "new-model", endpoint=f"https://{host}/v1/chat/completions" if host else ""
    )
    key = ApiKey(TOKEN)
    prompted = []

    def select(message, options, **_):
        if message == "API provider":
            return provider
        if message == "Model":
            return next(option.value for option in options if option.name == "Enter a model ID manually")
        assert message == "Reasoning level"
        return "default"

    monkeypatch.setattr(cli, "_ask_select", select)
    monkeypatch.setattr(
        cli,
        "_ask_text",
        lambda message, _: selected.endpoint if message.startswith("Full HTTPS") else selected.model,
    )
    monkeypatch.setattr(cli, "_ask_confirm", lambda _: confirm)
    monkeypatch.setattr(cli, "_read_api_key", lambda existing: prompted.append(existing) or existing)
    monkeypatch.setattr(api_catalog, "discover_models", lambda *args: {})
    monkeypatch.setattr(api_catalog, "reasoning_levels", lambda *args: ())
    with cli.click.Context(cli.cli) as ctx:
        ctx.meta[cli._API_SETTINGS] = current, key
        result = cli._choose_api(current, key)
        assert cli._api_settings() == (current, key)
    if current.credential_scope == selected.credential_scope:
        assert prompted == [key] and result == (selected, key)
    else:
        assert prompted == ([None] if confirm else []) and result is None


def test_hidden_entry_refuses_echo_fallback(monkeypatch):
    import getpass
    from warnings import warn

    def unsafe_getpass(_prompt):
        warn("Terminal does not support hidden input", getpass.GetPassWarning, stacklevel=2)
        pytest.fail("An echoed key prompt was allowed")

    monkeypatch.setattr(cli, "interactive_input", lambda: True)
    monkeypatch.setattr(getpass, "getpass", unsafe_getpass)
    with pytest.raises(ValueError, match="Hidden input is unavailable"):
        cli._read_api_key(None)


def test_invalid_hidden_key_is_retried_without_echo(monkeypatch, capsys):
    import getpass

    values = iter([TOKEN + "\t", " " + TOKEN + " "])
    drained = []
    monkeypatch.setattr(cli, "interactive_input", lambda: True)
    monkeypatch.setattr(cli, "discard_pending_input", lambda: drained.append(True))
    monkeypatch.setattr(getpass, "getpass", lambda prompt: next(values))
    key = cli._read_api_key(None)
    assert len(drained) == 2
    assert key.headers("openai")["Authorization"] == "Bearer " + TOKEN
    output = capsys.readouterr().out
    assert "Enter a valid API key" in output and TOKEN not in output
