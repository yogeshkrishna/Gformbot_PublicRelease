"""Hold a session credential outside persisted generation settings."""

import re

_TOKEN = re.compile(r"[A-Za-z0-9._~+/=\-]{8,8192}")
_ESCAPED_ASCII = re.compile(r"\\u00([a-fA-F0-9]{2})")


class ApiKey:
    __slots__ = ("_value",)

    def __init__(self, value):
        value = value.strip(" ")
        if not _TOKEN.fullmatch(value):
            raise ValueError("Enter a valid API key without spaces or line breaks.")
        self._value = value

    def headers(self, provider):
        if provider == "gemini":
            return {"x-goog-api-key": self._value}
        if provider == "azure":
            return {"api-key": self._value}
        if provider == "anthropic":
            return {"Authorization": f"Bearer {self._value}", "anthropic-version": "2026-10-21"}
        return {"Authorization": f"Bearer {self._value}"}

    def for_storage(self):
        """Reveal only for an explicitly requested secure-store write."""
        return self._value

    def guard(self, text):
        # The engine decodes JSON records before saving them. Check escaped credentials as well.
        decoded = _ESCAPED_ASCII.sub(lambda match: chr(int(match[1], 16)), text).replace(r"\/", "/")
        if self._value in text or self._value in decoded:
            raise ValueError("The API key appeared in generation data. Remove it and try again.")
