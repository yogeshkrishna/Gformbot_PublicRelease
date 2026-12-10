"""Send user-approved feedback with its delivery and rate-limit identifiers."""

import re
import sqlite3

from . import usage_reporting

MAX_MESSAGE_LENGTH = 2000
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff]")


def validate_message(message):
    if not 1 <= len(message.strip()) <= MAX_MESSAGE_LENGTH:
        raise ValueError(f"Enter feedback of up to {MAX_MESSAGE_LENGTH:,} characters.")
    if _CONTROL.search(message):
        raise ValueError("Remove unsupported control characters and try again.")


def _request(path, payload):
    usage_url = usage_reporting.ENDPOINT
    if not usage_url.startswith("https://") or not usage_url.endswith("/v1/usage"):
        return 0, None
    try:
        installation_id = usage_reporting.installation_id()
    except (OSError, sqlite3.Error):
        return 0, None
    status, retry_after = usage_reporting.post_json(
        usage_url.removesuffix("usage") + path, {"installation_id": installation_id, **payload}
    )
    seconds = int(retry_after) if status == 429 and re.fullmatch(r"[0-9]{1,4}", retry_after or "") else None
    return status, seconds


def check_feedback():
    return _request("feedback/status", {})


def post_feedback(request_id, message):
    validate_message(message)
    return _request("feedback", {"request_id": request_id, "message": message.strip()})
