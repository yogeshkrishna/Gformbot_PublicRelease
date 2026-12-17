"""Collect local schedule times and spread send targets across the window."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from time import time

from .terminal import prompt_steps

_DURATION = re.compile(r"(?:in\s+)?([1-9][0-9]{0,8})\s*([mhd])", re.IGNORECASE)
_SECONDS_PER_UNIT = {"m": 60, "h": 3600, "d": 86400}
_LOCAL_DATE_TIME = re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}")
_FINISH_OFFSET = 25 * 60 * 60
_TIME_EXAMPLES = "Use a duration like 30m, 2h, or 1d, or a date and time like 2027-03-10 14:30."


@dataclass(frozen=True)
class Window:
    """A send window expressed as UTC epoch seconds."""

    start: float
    end: float

    def __post_init__(self):
        if not math.isfinite(self.start) or not math.isfinite(self.end) or self.end <= self.start:
            raise ValueError("Choose a finish time after the start.")

    def send_times(self, count: int) -> tuple[float, ...]:
        if count < 1:
            raise ValueError("A schedule needs at least one response.")
        interval = (self.end - self.start) / count
        if interval < 1:
            raise ValueError(f"Allow at least {count} seconds for {count} responses.")
        return tuple(self.start + (index + 0.5) * interval for index in range(count))


def format_time(timestamp: float) -> str:
    local = datetime.fromtimestamp(timestamp, timezone.utc).astimezone()
    offset = local.strftime("%z")
    clock = "%H:%M:%S" if local.second else "%H:%M"
    return f"{local:%d %b %Y}, {local.strftime(clock)} (UTC{offset[:3]}:{offset[3:]})"


def format_window(window: Window) -> str:
    return f"{format_time(window.start)} to {format_time(window.end)}"


def _read_time(value: str, relative_to: float) -> float:
    if duration := _DURATION.fullmatch(value):
        count, unit = duration.groups()
        timestamp = relative_to + int(count) * _SECONDS_PER_UNIT[unit.lower()]
        try:
            datetime.fromtimestamp(timestamp, timezone.utc)
        except (OverflowError, OSError, ValueError) as exc:
            raise ValueError("That duration ends beyond the supported date range.") from exc
        return timestamp
    if not _LOCAL_DATE_TIME.match(value):
        raise ValueError(_TIME_EXAMPLES)
    try:
        # Python 3.10's fromisoformat does not accept a trailing Z.
        parsed = datetime.fromisoformat(value.removesuffix("Z") + ("+00:00" if value.endswith("Z") else ""))
        if parsed.tzinfo is not None:
            return parsed.timestamp()
        valid_times = local_instants(parsed)
    except (OverflowError, OSError, ValueError) as exc:
        raise ValueError("Enter a valid date and time in YYYY-MM-DD HH:MM format.") from exc
    if not valid_times:
        raise ValueError("That local time does not exist after the clock change. Pick another time.")
    if len(valid_times) > 1:
        raise ValueError(
            "That local time occurs twice. Add its UTC offset, like -04:00, or pick another time."
        )
    return valid_times[0]


def local_instants(value: datetime) -> tuple[float, ...]:
    """Find the local wall time's instants, including both sides of a clock change."""
    candidates = {value.replace(fold=fold).timestamp() for fold in (0, 1)}
    return tuple(sorted(stamp for stamp in candidates if datetime.fromtimestamp(stamp) == value))


def _next_ten_minutes(now: float) -> float:
    local = datetime.fromtimestamp(now)
    return math.floor(now) + (10 - local.minute % 10) * 60 - local.second


def prompt_window(count: int, *, ask_text, info, picker=None, clock=time) -> Window:
    """Collect an editable start and finish in the computer's local time zone."""
    selected_start = _next_ten_minutes(clock())

    def ask(label, default, validate, base, *, allow_now=False):
        if picker is not None:
            return picker(label, default, validate)
        text = datetime.fromtimestamp(default, timezone.utc).astimezone().isoformat(" ", timespec="minutes")
        while True:
            try:
                entered = ask_text(label, text).strip()
                if allow_now and entered.casefold() == "now":
                    return base()
                selected = _read_time(entered, base())
                validate(selected)
                return selected
            except ValueError as exc:
                info(str(exc))

    def validate_start(value):
        if value < clock():
            raise ValueError("That start has passed. Choose a future time.")
        try:
            datetime.fromtimestamp(value + _FINISH_OFFSET, timezone.utc).astimezone()
        except (OverflowError, OSError, ValueError) as exc:
            raise ValueError("Choose an earlier start so the finish fits on the calendar.") from exc

    def start(_):
        nonlocal selected_start
        if picker is None:
            info(f"Times use your computer's time zone. {_TIME_EXAMPLES}")
        now = clock()
        if selected_start < now:
            selected_start = _next_ten_minutes(now)
        selected_start = ask("Start sending", selected_start, validate_start, clock, allow_now=True)
        return selected_start

    def finish(choices):
        earliest = choices[0]

        def validate_finish(value):
            if value <= earliest:
                raise ValueError("Choose a finish time after the start.")
            if value - max(earliest, clock()) < count:
                raise ValueError(
                    f"Choose a later finish. Allow at least {count} seconds for {count} responses."
                )

        if picker is None:
            info(f"Starts {format_time(earliest)}. A finish duration is measured from this start.")
        latest = ask("Finish by", earliest + _FINISH_OFFSET, validate_finish, lambda: earliest)
        return Window(earliest, latest)

    return prompt_steps(start, finish)[1]
