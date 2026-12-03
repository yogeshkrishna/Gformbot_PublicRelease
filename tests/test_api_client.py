"""Exercise the opt-in client and preserve the release's batch orchestration."""

import json
from io import BytesIO

import pytest
from click.testing import CliRunner

from gformbot import api_client, api_vault, chatgpt_http, cli, previews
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
    auth = []

    def text(prompt, default):
        expected, value = next(fields)
        assert prompt.startswith(expected)
        return value

    def consent(prompt):
        assert "models.example.test" in prompt
        return confirm

    def key(previous):
        assert previous is None
        auth.append(True)
        return ApiKey(TOKEN)

    monkeypatch.setattr(cli, "_ask_select", lambda *a, **kw: "custom")
    monkeypatch.setattr(cli, "_ask_text", text)
    monkeypatch.setattr(cli, "_ask_confirm", consent)
    monkeypatch.setattr(cli, "_read_api_key", key)
    result = cli._choose_api(None, None)
    assert bool(auth) is confirm
    if confirm:
        assert result[0] == ApiOptions("custom", "new/test-model", "high", endpoint)
    else:
        assert result is None
    output = capsys.readouterr().out
    assert "Enter a full HTTPS API endpoint" in output
    assert "Enter a valid model" in output
    assert "Enter a reasoning level such as" in output
    assert TOKEN not in output


def test_doctor_starts_with_builtin_generation():
    result = CliRunner().invoke(cli.cli, ["doctor", "--check"])
    assert result.exit_code == 0, result.output
    assert "ChatGPT guest" in result.output and "API key" in result.output and "None" in result.output


def test_check_setup_remembers_reuses_and_forgets_key_across_sessions(monkeypatch, tmp_path):
    class Vault:
        stored = None

        def load(self, options):
            assert options == PROFILE
            return self.stored

        def save(self, options, key):
            assert options == PROFILE
            self.stored = key

        def forget(self, options):
            assert options == PROFILE
            self.stored = None

    vault = Vault()
    monkeypatch.setattr(api_vault, "open_vault", lambda: vault)
    monkeypatch.setattr(api_vault, "index_path", lambda: tmp_path / "index.json")
    monkeypatch.setattr(cli, "_wizard", cli._check_setup)
    monkeypatch.setattr(cli, "_ask_confirm", lambda _: True)
    monkeypatch.setattr(cli, "_read_api_key", lambda _: ApiKey(TOKEN))
    fields = iter([PROFILE.model, PROFILE.reasoning])
    monkeypatch.setattr(cli, "_ask_text", lambda *args: next(fields))
    first = iter(["api", PROFILE.provider, "back"])
    monkeypatch.setattr(cli, "_ask_select", lambda *args, **kwargs: next(first))
    runner = CliRunner()
    added = runner.invoke(cli.cli)
    assert added.exit_code == 0, added.output
    assert api_vault.last_profile() == PROFILE and vault.stored is not None
    assert TOKEN not in added.output and TOKEN not in (tmp_path / "api-profile.json").read_text()

    monkeypatch.setattr(cli, "_read_api_key", lambda _: pytest.fail("The saved key should be reused"))
    second = iter(["saved", "use", "forget", "back"])
    monkeypatch.setattr(cli, "_ask_select", lambda *args, **kwargs: next(second))
    reused = runner.invoke(cli.cli)
    assert reused.exit_code == 0, reused.output
    initial_guest, using_api, after_forgetting = reused.output.split("ChatGPT guest")
    assert (
        initial_guest and "Set (this session)" in using_api and "Set (this session)" not in after_forgetting
    )
    assert "Saved API key removed" in using_api and TOKEN not in reused.output
    assert api_vault.last_profile() is None and vault.stored is None


def test_vault_failure_keeps_new_key_in_session(monkeypatch, capsys):
    class UnavailableVault:
        def load(self, options):
            raise ValueError("Vault unavailable.")

        def save(self, options, key):
            raise ValueError("Could not save key.")

    monkeypatch.setattr(cli, "_ask_confirm", lambda _: True)
    key = ApiKey(TOKEN)
    monkeypatch.setattr(cli, "_read_api_key", lambda _: key)
    monkeypatch.setattr(
        api_vault, "remember_profile", lambda _: pytest.fail("Saving settings without a vault key")
    )
    assert cli._select_api_key(PROFILE, None, None, UnavailableVault()) == (PROFILE, key)
    output = capsys.readouterr().out
    assert "Vault unavailable" in output and "active for this session" in output
    assert TOKEN not in output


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
