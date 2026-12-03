"""Provider options and wire formats stay independent of model-name guesses."""

from copy import deepcopy

import pytest

from gformbot import api_protocol
from gformbot.api_options import ApiOptions

MESSAGES = [
    {"role": "system", "content": "Return JSONL; preserve café and line breaks."},
    {"role": "user", "content": "First request"},
    {"role": "assistant", "content": "Previous answer"},
    {"role": "user", "content": "Next request\nمرحبا"},
]
TEXT = '{"profile_id":1,"answers":{"1":"café\\nمرحبا"}}'
PROVIDERS = [
    ("openai", "responses", ""),
    ("openai-chat", "chat", ""),
    ("anthropic", "messages", ""),
    ("gemini", "gemini", ""),
    ("groq", "chat", ""),
    ("openrouter", "chat", ""),
    ("xai", "responses", ""),
    ("deepseek", "chat", ""),
    ("mistral", "chat", ""),
    ("azure", "chat", "https://example.openai.azure.com/openai/v1/chat/completions"),
    ("bedrock", "chat", "https://bedrock-mantle.us-east-1.api.aws/v1/chat/completions"),
    ("custom", "chat", "https://proxy.example:8443/v1/chat/completions"),
    ("custom-responses", "responses", "https://proxy.example/v1/responses"),
]


@pytest.mark.parametrize("provider,protocol,endpoint", PROVIDERS)
def test_provider_payload_keeps_model_and_text_without_reasoning_defaults(provider, protocol, endpoint):
    options = ApiOptions(provider, "future-text-model-42", endpoint=endpoint)
    before = deepcopy(MESSAGES)
    body = api_protocol.payload(options, MESSAGES)
    assert options.spec.protocol == protocol
    assert options.reasoning_value is None
    assert MESSAGES == before
    assert not {"reasoning", "reasoning_effort", "thinking", "output_config"}.intersection(body)
    if protocol == "responses":
        assert body["model"] == options.model
        assert body["input"] == MESSAGES
    elif protocol == "chat":
        assert body["model"] == options.model
        assert body["messages"] == MESSAGES
    elif protocol == "messages":
        assert body["model"] == options.model
        assert body["system"] == MESSAGES[0]["content"]
        assert body["messages"] == MESSAGES[1:]
        assert type(body["max_tokens"]) is int and body["max_tokens"] > 0
    else:
        assert options.url.endswith("/models/future-text-model-42:generateContent")
        assert body["systemInstruction"] == {"parts": [{"text": MESSAGES[0]["content"]}]}
        assert body["contents"] == [
            {
                "role": "model" if message["role"] == "assistant" else "user",
                "parts": [{"text": message["content"]}],
            }
            for message in MESSAGES[1:]
        ]
        assert "thinkingConfig" not in body.get("generationConfig", {})


@pytest.mark.parametrize(
    "provider,reasoning,expected",
    [
        ("openai", "low", {"reasoning": {"effort": "low"}}),
        ("openai-chat", "high", {"reasoning_effort": "high"}),
        ("anthropic", "medium", {"output_config": {"effort": "medium"}}),
        ("anthropic", "2048", {"thinking": {"type": "enabled", "budget_tokens": 2048}}),
        ("gemini", "low", {"generationConfig": {"thinkingConfig": {"thinkingLevel": "LOW"}}}),
        ("gemini", "2048", {"generationConfig": {"thinkingConfig": {"thinkingBudget": 2048}}}),
        ("openrouter", "4096", {"reasoning": {"max_tokens": 4096, "exclude": True}}),
    ],
)
def test_explicit_reasoning_uses_provider_wire_format(provider, reasoning, expected):
    body = api_protocol.payload(ApiOptions(provider, "future-text-model-42", reasoning), MESSAGES)
    for field, value in expected.items():
        if field == "generationConfig":
            assert body[field]["thinkingConfig"] == value["thinkingConfig"]
        else:
            assert body[field] == value
    if provider == "anthropic" and not reasoning.isdigit():
        assert "thinking" not in body  # Effort does not imply adaptive mode for an unknown model.


def test_json_options_are_explicit_and_cannot_replace_pinned_request_identity():
    options = ApiOptions(
        "openai", "future-text-model-42", '{"reasoning":{"effort":"high"},"max_output_tokens":4096}'
    )
    body = api_protocol.payload(options, MESSAGES)
    assert body["reasoning"] == {"effort": "high"}
    assert body["max_output_tokens"] == 4096
    assert body["model"] == options.model and body["input"] == MESSAGES
    for setting in (
        '{"model":"other"}',
        '{"input":"replacement"}',
        '{"api_key":"secret"}',
        '{"endpoint":"https://other.example"}',
    ):
        with pytest.raises(ValueError):
            ApiOptions("openai", "future-text-model-42", setting)


@pytest.mark.parametrize(
    "provider,reasoning",
    [
        ("openai", "1024"),
        ("anthropic", "-1"),
        ("gemini", "-2"),
        ("openai", "[]"),
        ("openai", "null"),
        ("openai", '{"temperature":NaN}'),
        ("openai", '{"temperature":1e999}'),
    ],
)
def test_invalid_reasoning_is_rejected_before_transport(provider, reasoning):
    with pytest.raises(ValueError):
        ApiOptions(provider, "future-text-model-42", reasoning)


@pytest.mark.parametrize("provider,protocol,endpoint", PROVIDERS)
def test_settings_roundtrip_without_credentials(provider, protocol, endpoint):
    original = ApiOptions(provider, "future-text-model-42", "low", endpoint)
    saved = original.to_dict()
    assert ApiOptions.from_dict(saved) == original
    assert set(saved) <= {"provider", "model", "reasoning", "endpoint"}
    with pytest.raises(ValueError):
        ApiOptions.from_dict({**saved, "api_key": "must-not-be-saved"})


def test_key_scope_pins_custom_destination_but_not_model():
    first = ApiOptions("custom", "model-one", endpoint="https://PROXY.example:443/v1/chat/completions")
    same = ApiOptions("custom", "model-two", endpoint="https://proxy.example/v1/chat/completions")
    other_path = ApiOptions("custom", "model-one", endpoint="https://proxy.example/other/chat/completions")
    other_host = ApiOptions("custom", "model-one", endpoint="https://other.example/v1/chat/completions")
    assert first.url == same.url
    assert first.credential_scope == same.credential_scope
    assert first.credential_scope != other_path.credential_scope != other_host.credential_scope
    assert (
        ApiOptions("openai", "model-one").credential_scope
        == ApiOptions("openai", "model-two").credential_scope
    )
    assert (
        ApiOptions("openai", "model-one").credential_scope
        != ApiOptions("openai-chat", "model-one").credential_scope
    )


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://proxy.example/v1/chat/completions",
        "https://user:password@proxy.example/v1/chat/completions",
        "https://proxy.example/v1/chat/completions?key=secret",
        "https://proxy.example/v1/chat/completions#fragment",
        "https://proxy.example/v1/../chat/completions",
        "https://proxy.example/v1/./chat/completions",
        "https://proxy.example/v1//chat/completions",
        "https://proxy.example/v1/%2e%2e/chat/completions",
        "https://proxy.example/v1/%2fchat/completions",
        "https://proxy.example/v1/%252e%252e/chat/completions",
        "https://proxy.example/v1/%00/chat/completions",
        "https://proxy.example\\@other.example/v1/chat/completions",
        "https://proxy.example:0/v1/chat/completions",
        "https://proxy.example:65536/v1/chat/completions",
        "https://proxy.example/\nchat/completions",
    ],
)
def test_endpoint_abuse_is_rejected(endpoint):
    with pytest.raises(ValueError):
        ApiOptions("custom", "future-text-model-42", endpoint=endpoint)


@pytest.mark.parametrize("host", ["example.openai.azure.com", "example.services.ai.azure.com"])
def test_azure_requires_official_v1_destination(host):
    assert ApiOptions("azure", "my-deployment", endpoint=f"https://{host}/openai/v1/chat/completions").url
    with pytest.raises(ValueError):
        ApiOptions(
            "azure",
            "my-deployment",
            endpoint="https://example.openai.azure.com.attacker.example/openai/v1/chat/completions",
        )


def test_gemini_model_prefix_is_normalized_without_endpoint_injection():
    assert ApiOptions("gemini", "models/gemini-future").url == ApiOptions("gemini", "gemini-future").url
    for model in ("../secret", "models/../secret", "models/x/y", "model?key=secret", "model#fragment"):
        with pytest.raises(ValueError):
            ApiOptions("gemini", model)


def response_body(protocol, *, limited=False):
    if protocol == "responses":
        return {
            "status": "incomplete" if limited else "completed",
            "incomplete_details": {"reason": "max_output_tokens"} if limited else None,
            "output": [
                {"type": "reasoning", "summary": [{"type": "summary_text", "text": "Ignore this thought"}]},
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": TEXT}]},
            ],
        }
    if protocol == "chat":
        return {
            "choices": [
                {
                    "finish_reason": "length" if limited else "stop",
                    "message": {
                        "role": "assistant",
                        "content": TEXT,
                        "reasoning_content": "Ignore this thought",
                    },
                }
            ]
        }
    if protocol == "messages":
        return {
            "stop_reason": "max_tokens" if limited else "end_turn",
            "content": [
                {"type": "thinking", "thinking": "Ignore this thought"},
                {"type": "text", "text": TEXT},
            ],
        }
    return {
        "candidates": [
            {
                "finishReason": "MAX_TOKENS" if limited else "STOP",
                "content": {
                    "role": "model",
                    "parts": [{"thought": True, "text": "Ignore this thought"}, {"text": TEXT}],
                },
            }
        ]
    }


@pytest.mark.parametrize("protocol", ["responses", "chat", "messages", "gemini"])
@pytest.mark.parametrize("limited", [False, True])
def test_reply_preserves_answer_text_and_reports_token_limits(protocol, limited):
    assert api_protocol.reply(protocol, response_body(protocol, limited=limited)) == (TEXT, limited)


@pytest.mark.parametrize(
    "protocol,body",
    [
        ("responses", {"status": "failed", "output": []}),
        (
            "responses",
            {"status": "incomplete", "incomplete_details": {"reason": "content_filter"}, "output": []},
        ),
        (
            "responses",
            {
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "refusal", "refusal": "No"}],
                    }
                ],
            },
        ),
        ("chat", {"choices": [{"finish_reason": "content_filter", "message": {"content": TEXT}}]}),
        ("chat", {"choices": [{"finish_reason": "stop", "message": {"content": None, "refusal": "No"}}]}),
        ("messages", {"stop_reason": "refusal", "content": [{"type": "text", "text": TEXT}]}),
        ("messages", {"stop_reason": "tool_use", "content": [{"type": "tool_use", "name": "unexpected"}]}),
        ("gemini", {"promptFeedback": {"blockReason": "SAFETY"}}),
        ("gemini", {"candidates": [{"finishReason": "SAFETY", "content": {"parts": [{"text": TEXT}]}}]}),
    ],
)
def test_reply_never_accepts_refusal_or_failure_as_generated_answers(protocol, body):
    with pytest.raises(ValueError):
        api_protocol.reply(protocol, body)


@pytest.mark.parametrize("protocol", ["responses", "chat", "messages", "gemini"])
@pytest.mark.parametrize("body", [None, [], {}, {"unexpected": "value"}])
def test_malformed_replies_fail_at_protocol_boundary(protocol, body):
    with pytest.raises(ValueError):
        api_protocol.reply(protocol, body)
