"""Discover text models and the reasoning settings supported by their provider."""

import json
import re
from time import monotonic
from urllib.parse import unquote, urlsplit, urlunsplit

import certifi
import urllib3

from .api_options import _endpoint_url, _validate_model

_OPENAI = "https://api.openai.com/v1/models"
_CATALOGS = {
    "openai": _OPENAI,
    "openai-chat": _OPENAI,
    "anthropic": "https://api.anthropic.com/v1/models?limit=1000",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1000",
    "groq": "https://api.groq.com/openai/v1/models",
    "openrouter": "https://openrouter.ai/api/v1/models/user",
    "xai": "https://api.x.ai/v1/language-models",
    "deepseek": "https://api.deepseek.com/models",
    "mistral": "https://api.mistral.ai/v1/models",
}
_PREFERRED = {
    "openai": ("gpt-6.2-sol", "gpt-6.1-terra", "gpt-6-luna", "gpt-5.6-terra", "gpt-5.4-mini"),
    "anthropic": ("claude-sonnet-5-5", "claude-sonnet-5", "claude-sonnet-4-6", "claude-haiku-5-5"),
    "gemini": ("gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.6-flash", "gemini-3.5-flash"),
    "groq": ("openai/gpt-oss-120b", "qwen/qwen3.8-27b", "openai/gpt-oss-20b"),
    "openrouter": ("google/gemini-3.8-flash", "openai/gpt-6-luna", "deepseek/deepseek-v4-flash"),
    "xai": ("grok-4.7", "grok-4.6", "grok-4.5", "grok-4.3"),
    "deepseek": ("deepseek-flash", "deepseek-v4-flash", "deepseek-v4-pro"),
    "mistral": ("mistral-medium-3-5", "mistral-small-2603", "mistral-large-4-0"),
}
_NON_TEXT = re.compile(
    r"(?:^|[/:._-])(?:embed(?:ding)?s?|rerank(?:er)?|moderation|guard|audio|voice|speech|whisper"
    r"|transcribe|transcription|tts|asr|realtime|live|image|imagen|imagine|video|dall-e|sora|veo|lyria"
    r"|classifier|voxtral|ocr|cyber|daybreak|rosalind)(?:[/:._-]|$)"
)
_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
_BALANCED = ("low", "medium", "high")
_RELEASE_DATE = re.compile(r"-(?:20[0-9]{6}|20[0-9]{2}-[0-9]{2}-[0-9]{2})$")
_MAX_BYTES = 4 * 1024 * 1024
_TIMEOUT = 6


class CatalogError(ValueError):
    def __init__(self, message, *, status=None):
        super().__init__(message)
        self.status = status


def reasoning_levels(provider: str, model: str) -> tuple[str, ...]:
    """Use documented model-specific settings when the catalog has no level metadata."""
    model = _RELEASE_DATE.sub("", model.removeprefix("models/"))
    if provider in {"openai", "openai-chat"}:
        if model in {"gpt-6.2-sol", "gpt-6.2-astra"}:
            return (*_BALANCED, "xhigh", "max")
        if model in {"gpt-6.1-terra", "gpt-6-luna"}:
            return ("none", *_BALANCED, "xhigh", "max")
        if model == "gpt-5.4-mini":
            return ("none", *_BALANCED, "xhigh")
    elif provider == "anthropic":
        if model in {"claude-sonnet-4-6", "claude-opus-4-6"}:
            return (*_BALANCED, "max")
        if model in {
            "claude-opus-5-5",
            "claude-opus-5",
            "claude-opus-4-8",
            "claude-opus-4-7",
            "claude-sonnet-5-5",
            "claude-sonnet-5",
            "claude-haiku-5-5",
            "claude-fable-5-2",
            "claude-fable-5-1",
            "claude-fable-5",
            "claude-mythos-5-2",
            "claude-mythos-5-1",
            "claude-mythos-5",
        }:
            return (*_BALANCED, "xhigh", "max")
    elif provider == "gemini":
        if model in {"gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.1-pro-preview"}:
            return _BALANCED
        if model in {
            "gemini-3.6-flash",
            "gemini-3.5-flash",
            "gemini-3.5-flash-lite",
            "gemini-3-flash-preview",
        }:
            return ("minimal", *_BALANCED)
        if model == "gemini-3-pro-preview":
            return ("low", "high")
    elif provider == "groq":
        if model in {"openai/gpt-oss-20b", "openai/gpt-oss-120b"}:
            return _BALANCED
        if model == "qwen/qwen3.8-27b":
            return ("none", *_BALANCED)
        if model == "meta-models/muse-spark-open":
            return (*_BALANCED, "xhigh")
    elif provider == "xai" and model == "grok-4.7":
        return (*_BALANCED, "xhigh")
    elif provider == "deepseek" and model in {"deepseek-flash", "deepseek-v4-flash", "deepseek-v4-pro"}:
        return ("none", "low", "high", "max")
    elif provider == "mistral":
        if model in {"mistral-small-2603", "mistral-medium-3-5"}:
            return ("none", "high")
        if model in {"mistral-large-4", "mistral-large-4-0"}:
            return _BALANCED
        if model in {"zai-glm-5-3", "zai-glm-5-3-flash"}:
            return ("low", "high", "max")
    return ()


def _object(value):
    return value if isinstance(value, dict) else {}


def _reported_levels(provider, item):
    capabilities = _object(item.get("capabilities"))
    if provider == "anthropic" and isinstance(effort := capabilities.get("effort"), dict):
        return tuple(level for level in _LEVELS if _object(effort.get(level)).get("supported") is True)
    if provider == "xai" and isinstance(levels := capabilities.get("reasoning_effort"), list):
        return tuple(level for level in _LEVELS if level in levels)
    if provider == "deepseek" and isinstance(
        levels := _object(item.get("effort")).get("supported_levels"), list
    ):
        return ("none", *(level for level in ("low", "high", "max") if level in levels))
    if provider == "openrouter" and isinstance(reasoning := item.get("reasoning"), dict):
        levels = reasoning.get("supported_efforts", ())
        if levels is None:
            levels = _LEVELS
        if isinstance(levels, (list, tuple)):
            return tuple(
                level
                for level in _LEVELS
                if level in levels and (level != "none" or not reasoning.get("mandatory"))
            )
    return None


def _is_text_model(provider, model, item):
    if _NON_TEXT.search(model.lower()) or item.get("active") is False:
        return False
    if provider == "anthropic" and item.get("lifecycle") in ("deprecated", "retired"):
        return False
    if provider == "gemini":
        methods = item.get("supportedGenerationMethods")
        return isinstance(methods, list) and "generateContent" in methods
    if provider == "mistral" and _object(item.get("capabilities")).get("completion_chat") is False:
        return False
    modalities = _object(item.get("architecture")) if provider == "openrouter" else item
    for field in ("input_modalities", "output_modalities"):
        if isinstance(values := modalities.get(field), list) and "text" not in values:
            return False
    endpoints = item.get("endpoints")
    return not (
        provider == "openrouter"
        and isinstance(endpoints, list)
        and not any(isinstance(path, str) and path.endswith("/chat/completions") for path in endpoints)
    )


def _catalog_url(provider, endpoint):
    if provider == "bedrock" and endpoint:
        parts = urlsplit(_endpoint_url(provider, endpoint))
        if parts.hostname.startswith("bedrock-mantle."):
            return urlunsplit((parts.scheme, parts.netloc, "/v1/models", "", ""))
    return _CATALOGS.get(provider)


def _read_catalog(url, headers):
    deadline = monotonic() + _TIMEOUT
    pool = urllib3.PoolManager(cert_reqs="CERT_REQUIRED", ca_certs=certifi.where())
    reply = None
    try:
        reply = pool.request(
            "GET",
            url,
            headers={**headers, "Accept": "application/json", "Accept-Encoding": "identity"},
            timeout=urllib3.Timeout(total=_TIMEOUT, connect=2, read=2),
            preload_content=False,
            decode_content=False,
            redirect=False,
            retries=False,
        )
        if reply.status != 200:
            messages = {
                401: "The provider rejected the API key.",
                403: "This key does not have permission to list models.",
                429: "The provider is limiting model catalog requests.",
            }
            raise CatalogError(
                messages.get(reply.status, "The provider could not list models."), status=reply.status
            )
        body = bytearray()
        while monotonic() < deadline:
            chunk = reply.read1(min(16_384, _MAX_BYTES + 1 - len(body)))
            if not chunk:
                return json.loads(body)
            body.extend(chunk)
            if len(body) > _MAX_BYTES:
                raise CatalogError("The provider's model catalog was too large.")
        raise CatalogError("The model catalog request timed out.")
    except CatalogError:
        raise
    except (OSError, urllib3.exceptions.HTTPError):
        raise CatalogError("Could not reach the provider's model catalog.") from None
    except (ValueError, RecursionError):
        raise CatalogError("The provider returned an invalid model catalog.") from None
    finally:
        if reply is not None:
            reply.close()
            reply.release_conn()
        pool.clear()


def discover_models(provider: str, endpoint: str, key) -> dict[str, tuple[str, ...]]:
    """Get a model menu ordered with a suitable general-text model first."""
    if not (url := _catalog_url(provider, endpoint)):
        return {}
    key.guard(unquote(url))
    payload = _read_catalog(url, key.headers(provider))
    models = _object(payload).get("models" if provider in {"gemini", "xai"} else "data")
    if not isinstance(models, list):
        raise CatalogError("The provider returned an invalid model catalog.")
    eligible = {}
    for item in models:
        if not isinstance(item, dict):
            continue
        model = item.get("name" if provider == "gemini" else "id")
        try:
            _validate_model(provider, model)
            key.guard(model)
        except ValueError:
            continue
        if not _is_text_model(provider, model, item):
            continue
        if provider == "gemini":
            model = model.removeprefix("models/")
        reported = _reported_levels(provider, item)
        eligible[model] = reasoning_levels(provider, model) if reported is None else reported
    recommended = _PREFERRED.get("openai" if provider == "openai-chat" else provider, ())
    ordered = dict.fromkeys((*recommended, *sorted(eligible)))
    return {model: eligible[model] for model in ordered if model in eligible}
