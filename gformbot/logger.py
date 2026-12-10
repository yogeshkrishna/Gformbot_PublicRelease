"""Store and clear response activity without changing submission state."""

from __future__ import annotations

import csv
import json
import re
import stat
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .locking import file_lock

_HEADER = ["timestamp", "run", "status", "message", "answers"]
_IDENTIFIED_HEADER = _HEADER + ["batch_id", "form_url"]
_TITLED_HEADER = _IDENTIFIED_HEADER + ["form_title"]
_LEGACY_ID = re.compile(r"^\[batch=([^;]+); form=([^\]]*)\]\s*")


class _UnsupportedLogPath(ValueError):
    """The path does not contain a recognized GFormBot activity CSV."""


def _regular_file(path: Path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise _UnsupportedLogPath(f"Log path is not a file: {path}. Choose a regular local file.")
    attributes = getattr(info, "st_file_attributes", 0)
    if info.st_nlink > 1 or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise _UnsupportedLogPath(f"Choose a regular local file for activity logging: {path}")
    return info


def _log_lock(path: Path):
    _regular_file(path.with_name(path.name + ".lock"))
    return file_lock(path, timeout=5)


def _log_header(p: Path) -> list[str] | None:
    """Read and validate under the caller's log lock."""
    info = _regular_file(p)
    if info is not None and info.st_size:
        try:
            with p.open("r", encoding="utf-8-sig", newline="") as f:
                header = next(csv.reader(f), [])
        except (UnicodeError, csv.Error):
            header = []
        if header not in (_HEADER, _IDENTIFIED_HEADER, _TITLED_HEADER):
            raise _UnsupportedLogPath(
                f"Log {p} uses a different format. Choose another log_file "
                "in your config; the existing log was left unchanged."
            )
        return header
    return None


def validate_log_path(log_path: str | Path) -> None:
    """Reject incompatible existing logs without racing a writer's header."""
    p = Path(log_path)
    lock = _log_lock(p)
    if _regular_file(p) is None:
        return
    with lock:
        _log_header(p)


def log_result(
    log_path: str | Path,
    run_index: int,
    answer: dict[int, Any] | None,
    success: bool,
    message: str,
    *,
    batch_id: str = "",
    form_url: str = "",
    form_title: str = "",
    uncertain: bool = False,
) -> None:
    """Write one result, including answers only when supplied."""
    p = Path(log_path)
    serialized = "" if answer is None else json.dumps(answer, ensure_ascii=False, allow_nan=False)
    p.parent.mkdir(parents=True, exist_ok=True)
    with _log_lock(p):
        header = _log_header(p)
        write_header = header is None
        header = header or (_TITLED_HEADER if form_title else _IDENTIFIED_HEADER if batch_id else _HEADER)
        if batch_id and header == _HEADER:
            message = f"[batch={batch_id}; form={form_url}] {message}"

        if write_header:
            from .state import Journal

            Journal("").register_activity_log(p)
        with p.open("a", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            if write_header:
                writer.writerow(header)
            row = [
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
                run_index,
                "UNCERTAIN" if uncertain else "OK" if success else "ERROR",
                message,
                serialized,
            ]
            if header != _HEADER:
                row.extend([batch_id, form_url])
            if header == _TITLED_HEADER:
                row.append(form_title)
            writer.writerow(row)


@contextmanager
def _locked_activity_csv(path: Path):
    if _regular_file(path) is None:
        yield False
        return
    with _log_lock(path):
        yield _log_header(path) is not None


def clear_activity(log_path: str | Path) -> int:
    """Clear the CSV and journal activity for one log destination."""
    from .config import clean_path
    from .state import Journal

    path = log_path if isinstance(log_path, Path) else clean_path(log_path)
    with _locked_activity_csv(path) as has_csv:
        if has_csv:
            path.unlink()
        return has_csv + Journal.clear_activity(path)


def clear_all_activity(*log_paths: str | Path) -> tuple[int, list[Path]]:
    """Clear each known destination and retain failures for another attempt."""
    from .config import clean_path
    from .state import Journal

    paths = {clean_path(p).absolute() for p in log_paths} | Journal.activity_logs()
    removed, skipped = 0, []
    for path in sorted(paths):
        try:
            removed += clear_activity(path)
        except (OSError, ValueError):
            skipped.append(path)
    return removed, skipped


def recent_results(log_path: Path, last: int):
    """Read newest first across the supported on-disk log formats."""
    _regular_file(log_path)
    with log_path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            return [], 0
        if reader.fieldnames not in (_HEADER, _IDENTIFIED_HEADER, _TITLED_HEADER):
            raise ValueError(f"Unrecognized run log format: {log_path}")
        recent, skipped = deque(maxlen=last), 0
        for row in reader:
            if None in row or None in row.values():
                skipped += 1
                continue
            if match := _LEGACY_ID.match(row["message"]):
                row.setdefault("batch_id", match[1])
                row.setdefault("form_url", match[2])
                row["message"] = row["message"][match.end() :]
            recent.append(row)
    return list(reversed(recent)), skipped


def result_label(row):
    """Display a short form label when an older row has only the URL."""
    if row.get("form_title"):
        return row["form_title"]
    parts = row.get("form_url", "").split("/")
    if parts[-1] == "viewform" and len(parts) >= 2:
        return "Form " + parts[-2][-8:]
    return "Unknown form"


def result_time(row):
    try:
        return datetime.fromisoformat(row["timestamp"]).astimezone().strftime("%Y-%m-%d %H:%M")
    except (ValueError, OverflowError, OSError):
        return row["timestamp"]
