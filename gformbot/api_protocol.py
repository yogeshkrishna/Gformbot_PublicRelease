"""Translate the form generator's text turns to supported API protocols."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .api_options import ApiOptions


_INVALID = "The API returned malformed answer data."
_NOT_FINAL = "The API did not finish a text answer."
_REFUSED = "The API declined or filtered this answer."
_THINK = re.compile(r"\s*<think>", re.IGNORECASE)
_THINK_END = re.compile(r"</think>", re.IGNORECASE)


def _inference(options: ApiOptions) -> dict:
    value = options.reasoning_value
    if isinstance(value, dict):
        settings = value.copy()
    elif value is None:
        return {}
    elif options.spec.protocol == "gemini":
        thinking = {"thinkingBudget": value} if isinstance(value, int) else {"thinkingLevel": value.upper()}
        settings = {"generationConfig": {"thinkingConfig": thinking}}
    elif options.spec.protocol == "messages":
        if isinstance(value, int):
            settings = {
                "thinking": {"type": "enabled", "budget_tokens": value} if value else {"type": "disabled"}
            }
        else:
            settings = {"output_config": {"effort": value}}
    elif options.provider == "openrouter":
        reasoning = {"max_tokens": value} if isinstance(value, int) else {"effort": value}
        settings = {"reasoning": {**reasoning, "exclude": True}}
    elif options.spec.protocol == "responses":
        settings = {"reasoning": {"effort": value}}
    elif options.provider == "deepseek" and value == "none":
        settings = {"thinking": {"type": "disabled"}}
    else:
        settings = {"reasoning_effort": value}
    if options.provider == "openrouter" and ("reasoning" in settings or "reasoning_effort" in settings):
        settings["provider"] = {"require_parameters": True}
    return settings


def payload(options: ApiOptions, messages: list[dict[str, str]]) -> dict:
    """Preserve text and roles while adapting the request envelope."""
    settings = _inference(options)
    protocol = options.spec.protocol
    if protocol == "responses":
        settings.setdefault("max_output_tokens", 32_768)
        settings.update(model=options.model, input=messages, store=False, stream=False)
        if options.provider == "openai":
            settings["truncation"] = "disabled"
    elif protocol == "chat":
        settings.update(model=options.model, messages=messages, stream=False)
        if options.provider in ("openai-chat", "azure"):
            settings["store"] = False
    elif protocol in ("messages", "gemini"):
        system = "\n\n".join(message["content"] for message in messages if message["role"] == "system")
        turns = [message for message in messages if message["role"] != "system"]
        if protocol == "messages":
            thinking = settings.get("thinking")
            budget = thinking.get("budget_tokens", 0) if isinstance(thinking, dict) else 0
            settings.setdefault("max_tokens", max(8192, budget + 1024) if type(budget) is int else 8192)
            settings.update(model=options.model, messages=turns, stream=False)
            if system:
                settings["system"] = system
        else:
            settings["contents"] = [
                {
                    "role": "model" if turn["role"] == "assistant" else "user",
                    "parts": [{"text": turn["content"]}],
                }
                for turn in turns
            ]
            if system:
                settings["systemInstruction"] = {"parts": [{"text": system}]}
    else:
        raise ValueError("Unsupported API protocol.")
    return settings


def _object(value) -> dict:
    if not isinstance(value, dict):
        raise ValueError(_INVALID)
    return value


def _objects(value) -> list[dict]:
    if not isinstance(value, list):
        raise ValueError(_INVALID)
    return [_object(item) for item in value]


def _text(value) -> str:
    if not isinstance(value, str):
        raise ValueError(_INVALID)
    return value


def _blocks(value, *, text_type: str = "text") -> str:
    texts = []
    for part in _objects(value):
        kind = part.get("type")
        if kind in ("reasoning", "thinking", "redacted_thinking"):
            continue
        if kind == "refusal" or part.get("refusal"):
            raise ValueError(_REFUSED)
        if kind != text_type:
            raise ValueError(_NOT_FINAL)
        texts.append(_text(part.get("text")))
    return "".join(texts)


def _finished(reason, *, complete: tuple, limited: tuple) -> bool:
    if reason in complete:
        return False
    if reason in limited:
        return True
    if reason in ("refusal", "content_filter", "SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII"):
        raise ValueError(_REFUSED)
    raise ValueError(_NOT_FINAL)


def _responses(body: dict) -> tuple[str, bool]:
    status = body.get("status")
    if status == "incomplete":
        reason = _object(body.get("incomplete_details")).get("reason")
        limited = _finished(reason, complete=(), limited=("max_output_tokens", "max_messages"))
    else:
        limited = _finished(status, complete=("completed",), limited=())
    answers = []
    for item in _objects(body.get("output")):
        if item.get("type") == "reasoning":
            continue
        if item.get("type") != "message" or item.get("role", "assistant") != "assistant":
            raise ValueError(_NOT_FINAL)
        if item.get("phase") == "commentary":
            continue
        states = (None, "completed", "incomplete") if limited else (None, "completed")
        if item.get("status") not in states or item.get("phase") not in (None, "final_answer"):
            raise ValueError(_NOT_FINAL)
        answers.append(_blocks(item.get("content"), text_type="output_text"))
    return "\n".join(answers), limited


def _chat(body: dict) -> tuple[str, bool]:
    choices = _objects(body.get("choices"))
    if len(choices) != 1:
        raise ValueError(_INVALID)
    choice = choices[0]
    limited = _finished(choice.get("finish_reason"), complete=("stop",), limited=("length", "model_length"))
    message = _object(choice.get("message"))
    if message.get("refusal"):
        raise ValueError(_REFUSED)
    if (
        message.get("role", "assistant") != "assistant"
        or message.get("tool_calls")
        or message.get("function_call")
    ):
        raise ValueError(_NOT_FINAL)
    content = message.get("content")
    return (_blocks(content) if isinstance(content, list) else _text(content)), limited


def _gemini(body: dict) -> tuple[str, bool]:
    feedback = body.get("promptFeedback")
    if feedback is not None and _object(feedback).get("blockReason"):
        raise ValueError(_REFUSED)
    candidates = _objects(body.get("candidates"))
    if len(candidates) != 1:
        raise ValueError(_INVALID)
    candidate = candidates[0]
    limited = _finished(candidate.get("finishReason"), complete=("STOP",), limited=("MAX_TOKENS",))
    content = _object(candidate.get("content"))
    if content.get("role", "model") != "model":
        raise ValueError(_NOT_FINAL)
    texts = [
        _text(part.get("text")) for part in _objects(content.get("parts")) if part.get("thought") is not True
    ]
    return "".join(texts), limited


def reply(protocol: str, body: dict) -> tuple[str, bool]:
    """Return visible final text and whether the provider cut it short."""
    body = _object(body)
    if body.get("error") is not None or body.get("type") == "error":
        raise ValueError("The API returned an error instead of answer text.")
    if protocol == "responses":
        text, limited = _responses(body)
    elif protocol == "chat":
        text, limited = _chat(body)
    elif protocol == "messages":
        if body.get("role", "assistant") != "assistant":
            raise ValueError(_NOT_FINAL)
        limited = _finished(
            body.get("stop_reason"),
            complete=("end_turn", "stop_sequence"),
            limited=("max_tokens", "model_context_window_exceeded"),
        )
        text = _blocks(body.get("content"))
    elif protocol == "gemini":
        text, limited = _gemini(body)
    else:
        raise ValueError("Unsupported API protocol.")

    offset = 0
    while match := _THINK.match(text, offset):
        end = _THINK_END.search(text, match.end())
        if end is None:
            raise ValueError("The API returned no final answer text.")
        offset = end.end()
    if not (text := text[offset:].strip()):
        raise ValueError("The API returned no final answer text.")
    return text, limited
