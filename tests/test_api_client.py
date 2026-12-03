"""Exercise the opt-in client and preserve the release's batch orchestration."""

import json
from io import BytesIO

import pytest
from click.testing import CliRunner

from gformbot import api_client, chatgpt_http, cli, previews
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


def test_doctor_starts_with_builtin_generation():
    result = CliRunner().invoke(cli.cli, ["doctor", "--check"])
    assert result.exit_code == 0, result.output
    assert "ChatGPT guest" in result.output and "API key" in result.output and "None" in result.output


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
