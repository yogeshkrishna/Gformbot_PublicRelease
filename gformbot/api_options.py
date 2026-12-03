"""Non-secret provider settings for direct API generation."""

from __future__ import annotations

import ipaddress
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from urllib.parse import quote, unquote, urlsplit, urlunsplit


@dataclass(frozen=True, slots=True)
class ProviderSpec:
    label: str
    protocol: str
    url: str = ""


PROVIDERS = MappingProxyType(
    {
        "openai": ProviderSpec("OpenAI Responses", "responses", "https://api.openai.com/v1/responses"),
        "openai-chat": ProviderSpec(
            "OpenAI Chat Completions", "chat", "https://api.openai.com/v1/chat/completions"
        ),
        "anthropic": ProviderSpec("Anthropic Claude", "messages", "https://api.anthropic.com/v1/messages"),
        "gemini": ProviderSpec(
            "Google Gemini",
            "gemini",
            "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        ),
        "groq": ProviderSpec("Groq", "chat", "https://api.groq.com/openai/v1/chat/completions"),
        "openrouter": ProviderSpec("OpenRouter", "chat", "https://openrouter.ai/api/v1/chat/completions"),
        "xai": ProviderSpec("xAI Grok", "responses", "https://api.x.ai/v1/responses"),
        "deepseek": ProviderSpec("DeepSeek", "chat", "https://api.deepseek.com/chat/completions"),
        "mistral": ProviderSpec("Mistral", "chat", "https://api.mistral.ai/v1/chat/completions"),
        "azure": ProviderSpec("Azure OpenAI", "chat"),
        "bedrock": ProviderSpec("Amazon Bedrock", "chat"),
        "custom": ProviderSpec("Custom Chat Completions", "chat"),
        "custom-responses": ProviderSpec("Custom Responses", "responses"),
    }
)

_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_AUTHORITY = re.compile(r"(?P<host>\[[\da-f:.]+\]|[a-z0-9.-]+)(?::(?P<port>[0-9]{1,5}))?", re.I | re.ASCII)
_PATH = re.compile(r"(?:[A-Za-z0-9._~!$&'()*+,=:@/-]|%[0-9a-fA-F]{2})*")
_AMBIGUOUS_ESCAPE = re.compile(r"%(?:2[5ef]|3b|5c)", re.I)
_MODEL = re.compile(r"[A-Za-z0-9._~+/@:-]{1,300}")
_LEVEL = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")
_OPTIONS_FIELDS = frozenset({"provider", "model", "reasoning", "endpoint"})
_REASONING_FIELDS = frozenset(
    {
        "reasoning",
        "reasoning_effort",
        "reasoning_format",
        "include_reasoning",
        "thinking",
        "output_config",
        "generationConfig",
        "temperature",
        "top_p",
        "top_k",
        "max_output_tokens",
        "max_completion_tokens",
        "max_tokens",
        "seed",
        "verbosity",
        "presence_penalty",
        "frequency_penalty",
    }
)


def _endpoint_url(provider: str, endpoint: str) -> str:
    error = "Enter a full HTTPS API endpoint without credentials, a query, or a fragment."
    if not re.fullmatch(r"[!-~]{1,2048}", endpoint) or any(c in endpoint for c in "\\?#"):
        raise ValueError(error)

    try:
        parts = urlsplit(endpoint)
        authority = _AUTHORITY.fullmatch(parts.netloc)
        if parts.scheme != "https" or not authority:
            raise ValueError(error)
        host = authority["host"].lower()
        port = int(authority["port"] or "443")
        if host.startswith("["):
            host = f"[{ipaddress.IPv6Address(host[1:-1])}]"
        elif len(host) > 253 or not all(re.fullmatch(_DNS_LABEL, label) for label in host.split(".")):
            raise ValueError(error)
        if not 1 <= port <= 65535:
            raise ValueError(error)
    except ValueError:
        raise ValueError(error) from None

    path = parts.path or "/"
    try:
        valid_path = (
            _PATH.fullmatch(path)
            and "//" not in path
            and not {".", ".."}.intersection(path.split("/"))
            and not _AMBIGUOUS_ESCAPE.search(path)
            and unquote(path, errors="strict").isprintable()
        )
    except UnicodeError:
        valid_path = False
    if not valid_path:
        raise ValueError("The API endpoint contains an invalid or ambiguous path.")

    chat_path = "/openai/v1/chat/completions"
    if provider == "azure" and (
        port != 443
        or not re.fullmatch(rf"{_DNS_LABEL}\.(?:openai|services\.ai)\.azure\.com", host)
        or path != chat_path
    ):
        raise ValueError("Enter the Azure resource's /openai/v1/chat/completions HTTPS endpoint.")
    if provider == "bedrock":
        runtime = re.fullmatch(r"bedrock-runtime\.[a-z]{2}(?:-[a-z]+)+-\d+\.amazonaws\.com", host)
        mantle = re.fullmatch(r"bedrock-mantle\.[a-z]{2}(?:-[a-z]+)+-\d+\.api\.aws", host)
        if port != 443 or not (
            (runtime and path == chat_path) or (mantle and path in {chat_path, "/v1/chat/completions"})
        ):
            raise ValueError("Enter an official Bedrock Runtime or Mantle HTTPS Chat Completions endpoint.")
    return urlunsplit(("https", host if port == 443 else f"{host}:{port}", path, "", ""))


def _finite_number(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Reasoning options must use finite numbers.")
    return number


def _validate_model(provider: str, model: str) -> None:
    if (
        not isinstance(model, str)
        or not _MODEL.fullmatch(model)
        or {"", ".", ".."}.intersection(model.split("/"))
    ):
        raise ValueError("Enter a valid model or deployment ID.")
    if provider == "gemini" and "/" in model.removeprefix("models/"):
        raise ValueError("Enter a Gemini model ID, optionally prefixed by models/.")


def _reasoning_value(provider: str, reasoning: str) -> int | str | dict[str, object] | None:
    if not reasoning:
        return None
    if len(reasoning) > 2000:
        raise ValueError("Reasoning options must be 2,000 characters or fewer.")
    if re.fullmatch(r"-?[0-9]+", reasoning):
        parsed = int(reasoning)
        if provider not in {"anthropic", "gemini", "openrouter"} or parsed < (
            -1 if provider == "gemini" else 0
        ):
            raise ValueError("This provider does not accept that numeric reasoning budget.")
        return parsed
    if _LEVEL.fullmatch(reasoning) and reasoning not in {"true", "false", "null", "NaN", "Infinity"}:
        return reasoning
    try:
        options = json.loads(reasoning, parse_float=_finite_number, parse_constant=_finite_number)
    except (ValueError, RecursionError):
        raise ValueError("Enter a reasoning level, budget, or JSON object of generation options.") from None
    if not isinstance(options, dict) or options.keys() - _REASONING_FIELDS:
        raise ValueError("Reasoning JSON must be an object containing only generation options.")
    return options


@dataclass(frozen=True, slots=True)
class ApiOptions:
    provider: str
    model: str
    reasoning: str = ""
    endpoint: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.provider, str) or self.provider not in PROVIDERS:
            raise ValueError("Select a supported API provider.")
        _validate_model(self.provider, self.model)
        if not isinstance(self.reasoning, str) or not isinstance(self.endpoint, str):
            raise ValueError("API reasoning and endpoint settings must be text.")
        object.__setattr__(self, "reasoning", self.reasoning.strip())
        _reasoning_value(self.provider, self.reasoning)
        if not self.spec.url:
            object.__setattr__(self, "endpoint", _endpoint_url(self.provider, self.endpoint))
        elif self.endpoint:
            raise ValueError("This provider has a fixed API endpoint.")

    @property
    def spec(self) -> ProviderSpec:
        return PROVIDERS[self.provider]

    @property
    def url(self) -> str:
        if self.provider == "gemini":
            model = quote(self.model.removeprefix("models/"), safe="")
            return self.spec.url.format(model=model)
        return self.endpoint or self.spec.url

    @property
    def credential_scope(self) -> str:
        return f"{self.provider}:{self.endpoint}" if self.endpoint else self.provider

    @property
    def reasoning_value(self) -> int | str | dict[str, object] | None:
        return _reasoning_value(self.provider, self.reasoning)

    def to_dict(self) -> dict[str, str]:
        return {
            field: value
            for field in ("provider", "model", "reasoning", "endpoint")
            if (value := getattr(self, field))
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> ApiOptions:
        if (
            not isinstance(data, Mapping)
            or data.keys() - _OPTIONS_FIELDS
            or not {"provider", "model"} <= data.keys()
            or any(not isinstance(value, str) for value in data.values())
        ):
            raise ValueError("The saved API settings are invalid.")
        return cls(**data)
