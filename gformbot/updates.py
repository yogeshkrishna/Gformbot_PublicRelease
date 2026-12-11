"""Look up a newer stable release when the interactive menu opens."""

import json
import re
import sys
from concurrent.futures import Future
from pathlib import Path
from threading import Thread

from . import __version__

_PROJECT_URL = "https://pypi.org/pypi/gformbot/json"
_RELEASE = re.compile(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}")
_MAX_BYTES = 512 * 1024


def _latest_release() -> str | None:
    import certifi
    import urllib3

    try:
        with (
            urllib3.PoolManager(ca_certs=certifi.where()) as pool,
            pool.request(
                "GET",
                _PROJECT_URL,
                retries=False,
                redirect=False,
                preload_content=False,
                timeout=urllib3.Timeout(total=3),
            ) as response,
        ):
            if response.status != 200:
                return None
            data = response.read(_MAX_BYTES + 1)
        if len(data) > _MAX_BYTES:
            return None
        project = json.loads(data)
        latest = project["info"]["version"]
        if (
            not isinstance(latest, str)
            or not _RELEASE.fullmatch(latest)
            or not _RELEASE.fullmatch(__version__)
        ):
            return None
        if not any(isinstance(file, dict) and file.get("yanked") is False for file in project["urls"]):
            return None
        if tuple(map(int, latest.split("."))) > tuple(map(int, __version__.split("."))):
            return latest
    except (OSError, urllib3.exceptions.HTTPError, ValueError, KeyError, TypeError, RecursionError):
        pass
    return None


def start_check() -> Future[str | None]:
    """Check once for this launch, without delaying startup or keeping the CLI alive."""
    result: Future[str | None] = Future()
    try:
        Thread(target=lambda: result.set_result(_latest_release()), daemon=True).start()
    except (OSError, RuntimeError):
        result.set_result(None)
    return result


def upgrade_command() -> str:
    if (Path(sys.prefix) / "pipx_metadata.json").is_file():
        return "pipx upgrade gformbot"
    python = "py" if sys.platform == "win32" else "python3"
    return f"{python} -m pip install --upgrade gformbot"
