"""Implement the generation client's ask/cancel/close contract for optional HTTPS APIs."""

import json
from contextlib import nullcontext
from threading import Event
from time import monotonic
from urllib.parse import unquote

import certifi
import urllib3

from . import api_protocol
from .chatgpt_http import ChatHTTPError

_RESPONSE_LIMIT = 1_048_576
_HTTP_ERRORS = {
    400: "rejected the request. Check your model, settings, and request size.",
    401: "rejected the key. Replace it in Check setup.",
    402: "reported a billing or credit issue.",
    403: "denied access. Check the key's permissions for this model.",
    404: "could not find the model or endpoint.",
    413: "rejected the request size.",
    429: "limited this request. Check the provider's quota before resuming.",
}


class Client:
    def __init__(self, options, key, *, timing=None):
        self._options, self._key, self._timing = options, key, timing
        self._cancelled = Event()
        self._pool = urllib3.PoolManager(
            num_pools=1, maxsize=2, cert_reqs="CERT_REQUIRED", ca_certs=certifi.where()
        )
        if timing is not None:
            from .generation_timing import time_connections

            time_connections(self._pool)

    def cancel(self):
        self._cancelled.set()

    def close(self):
        self.cancel()
        self._pool.clear()

    def ask(self, messages, *, timeout=180):
        options = self._options
        name = options.spec.label
        if self._key is None:
            raise ChatHTTPError(
                f"This draft needs the key for its original {name} endpoint. Set it in Check setup."
            )
        request = json.dumps(
            api_protocol.payload(options, messages), ensure_ascii=False, separators=(",", ":")
        )
        self._key.guard(request)
        self._key.guard(unquote(options.url))
        timing = self._timing.request("provider") if self._timing is not None else nullcontext()
        with timing as stats:
            raw = self._send(request.encode(), timeout, stats)
            try:
                text, limited = api_protocol.reply(options.spec.protocol, json.loads(raw))
            except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError):
                raise ChatHTTPError(
                    f"{name} did not return usable text. Check the model and its settings."
                ) from None
            self._key.guard(text)
            if limited:
                raise ChatHTTPError(f"{name} reached its output limit.", partial_content=text, retryable=True)
            return text

    def _send(self, body, timeout, stats):
        response = None
        data = bytearray()
        deadline = monotonic() + timeout
        try:
            self._check_time(deadline)
            if stats is not None:
                stats["request_bytes"] = len(body)
            response = self._pool.request(
                "POST",
                self._options.url,
                body=body,
                headers={
                    **self._key.headers(self._options.provider),
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "Accept-Encoding": "identity",
                },
                preload_content=False,
                decode_content=False,
                redirect=False,
                retries=False,
                timeout=urllib3.Timeout(total=timeout, connect=min(5, timeout)),
            )
            if stats is not None:
                stats["status"] = response.status
            if response.status != 200:
                reason = _HTTP_ERRORS.get(response.status, f"returned HTTP {response.status}.")
                raise ChatHTTPError(f"{self._options.spec.label} {reason}", status=response.status)
            while True:
                self._check_time(deadline)
                chunk = response.read1(min(16_384, _RESPONSE_LIMIT + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > _RESPONSE_LIMIT:
                    raise ChatHTTPError("The API reply exceeded the local size limit.")
        except (TimeoutError, urllib3.exceptions.TimeoutError):
            raise ChatHTTPError("The API request timed out. Check provider usage before retrying.") from None
        except (OSError, urllib3.exceptions.HTTPError):
            raise ChatHTTPError(
                "The API request failed. Check the HTTPS connection and provider usage."
            ) from None
        finally:
            if response is not None:
                response.close()
                response.release_conn()
            if stats is not None:
                stats["response_bytes"] = len(data)
        return data

    def _check_time(self, deadline):
        if self._cancelled.is_set():
            raise ChatHTTPError("The API session was cancelled.")
        if monotonic() >= deadline:
            raise TimeoutError
