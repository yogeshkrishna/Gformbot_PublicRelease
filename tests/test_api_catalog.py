import json
from io import BytesIO
from unittest.mock import Mock

import pytest

from gformbot import api_catalog
from gformbot.api_key import ApiKey

SECRET = "synthetic-catalog-key"


def test_catalog_checks_only_authorized_url_and_filters_models(monkeypatch):
    reply = Mock(status=200)
    body = BytesIO(
        json.dumps(
            {
                "data": [
                    {"id": "text-embedding-3-large"},
                    {"id": "gpt-6-luna"},
                    {"id": "gpt-6.2-sol"},
                    {"id": SECRET},
                    {"id": "injected\x1b[1m"},
                ]
            }
        ).encode()
    )
    reply.read1.side_effect = body.read
    pool = Mock()
    pool.request.return_value = reply
    factory = Mock(return_value=pool)
    monkeypatch.setattr(api_catalog.urllib3, "PoolManager", factory)

    catalog = api_catalog.discover_models("openai", "", ApiKey(SECRET))

    assert list(catalog) == ["gpt-6.2-sol", "gpt-6-luna"]
    assert catalog["gpt-6.2-sol"] == ("low", "medium", "high", "xhigh", "max")
    assert catalog["gpt-6-luna"][0] == "none"
    assert factory.call_args.kwargs["cert_reqs"] == "CERT_REQUIRED"
    args, kwargs = pool.request.call_args
    assert args == ("GET", "https://api.openai.com/v1/models")
    assert kwargs["headers"]["Authorization"] == f"Bearer {SECRET}"
    assert kwargs["redirect"] is kwargs["retries"] is False
    reply.close.assert_called_once()
    reply.release_conn.assert_called_once()
    pool.clear.assert_called_once()


@pytest.mark.parametrize("status", [302, 401, 403, 429])
def test_catalog_does_not_read_untrusted_error_body(monkeypatch, status):
    reply = Mock(status=status)
    pool = Mock()
    pool.request.return_value = reply
    monkeypatch.setattr(api_catalog.urllib3, "PoolManager", Mock(return_value=pool))

    with pytest.raises(api_catalog.CatalogError) as error:
        api_catalog.discover_models("openai", "", ApiKey(SECRET))

    assert error.value.status == status
    assert SECRET not in str(error.value)
    reply.read1.assert_not_called()
    pool.request.assert_called_once()


def test_bedrock_never_guesses_a_model_catalog_on_custom_or_runtime_hosts(monkeypatch):
    read = Mock(return_value={"data": [{"id": "openai.gpt-oss-120b"}]})
    monkeypatch.setattr(api_catalog, "_read_catalog", read)
    key = ApiKey(SECRET)
    assert api_catalog.discover_models("custom", "https://example.test/v1/chat/completions", key) == {}
    runtime = "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1/chat/completions"
    assert api_catalog.discover_models("bedrock", runtime, key) == {}
    read.assert_not_called()

    mantle = "https://bedrock-mantle.us-east-1.api.aws/openai/v1/chat/completions"
    assert api_catalog.discover_models("bedrock", mantle, key) == {"openai.gpt-oss-120b": ()}
    read.assert_called_once_with(
        "https://bedrock-mantle.us-east-1.api.aws/v1/models", {"Authorization": f"Bearer {SECRET}"}
    )


@pytest.mark.parametrize(
    ("provider", "object_key", "item", "expected"),
    [
        (
            "anthropic",
            "data",
            {
                "id": "claude-sonnet-5",
                "capabilities": {"effort": {"low": {"supported": True}, "max": {"supported": False}}},
            },
            ("low",),
        ),
        (
            "deepseek",
            "data",
            {"id": "deepseek-flash", "effort": {"supported_levels": ["high", "unrecognized"]}},
            ("none", "high"),
        ),
        (
            "xai",
            "models",
            {"id": "grok-4.7", "capabilities": {"reasoning_effort": ["low", "xhigh"]}},
            ("low", "xhigh"),
        ),
        (
            "openrouter",
            "data",
            {
                "id": "google/gemini-3.8-flash",
                "reasoning": {"supported_efforts": ["high", "low", "none"], "mandatory": True},
            },
            ("low", "high"),
        ),
        (
            "openrouter",
            "data",
            {"id": "vendor/dynamic-effort", "reasoning": {"supported_efforts": None}},
            ("none", "minimal", "low", "medium", "high", "xhigh", "max"),
        ),
    ],
)
def test_provider_capabilities_override_documented_fallback(
    monkeypatch, provider, object_key, item, expected
):
    monkeypatch.setattr(api_catalog, "_read_catalog", lambda *_: {object_key: [item]})
    assert api_catalog.discover_models(provider, "", ApiKey(SECRET)) == {item["id"]: expected}


def test_gemini_filters_by_generation_method_and_removes_resource_prefix(monkeypatch):
    models = [
        {"name": "models/embedding-001", "supportedGenerationMethods": ["embedContent"]},
        {"name": "models/gemini-3.8-flash", "supportedGenerationMethods": ["generateContent"]},
        {"name": "models/gemini-3-flash-image", "supportedGenerationMethods": ["generateContent"]},
    ]
    monkeypatch.setattr(api_catalog, "_read_catalog", lambda *_: {"models": models})
    assert api_catalog.discover_models("gemini", "", ApiKey(SECRET)) == {
        "gemini-3.8-flash": ("low", "medium", "high")
    }


def test_claude_excludes_models_already_deprecated_or_retired(monkeypatch):
    models = [
        {"id": "claude-sonnet-4-6", "lifecycle": "deprecated"},
        {"id": "claude-opus-4-7", "lifecycle": "retired"},
        {"id": "claude-sonnet-5-5", "lifecycle": "active"},
    ]
    monkeypatch.setattr(api_catalog, "_read_catalog", lambda *_: {"data": models})
    assert list(api_catalog.discover_models("anthropic", "", ApiKey(SECRET))) == ["claude-sonnet-5-5"]
