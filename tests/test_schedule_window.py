import time
from datetime import datetime, timezone

import pytest

from gformbot.schedule_window import (
    Window,
    _next_ten_minutes,
    _read_time,
    format_time,
    format_window,
    local_instants,
    prompt_window,
)
from gformbot.terminal import PromptBack

NOW = 1_800_000_000


def test_targets_spread_inside_open_window():
    assert Window(NOW, NOW + 120).send_times(4) == (NOW + 15, NOW + 45, NOW + 75, NOW + 105)
    assert Window(NOW, NOW + 120).send_times(1) == (NOW + 60,)
    with pytest.raises(ValueError, match="at least"):
        Window(NOW, NOW + 2).send_times(3)


@pytest.mark.parametrize("end", [NOW, NOW - 1, float("nan"), float("inf")])
def test_invalid_windows(end):
    with pytest.raises(ValueError, match="after the start"):
        Window(NOW, end)


@pytest.mark.parametrize("entered", ["2027-03-10 14:30+05:30", "2027-03-10T09:00Z", "2027-03-10 09:00+00:00"])
def test_explicit_offsets_preserve_instant(entered):
    expected = datetime(2027, 3, 10, 9, tzinfo=timezone.utc).timestamp()
    assert _read_time(entered, NOW) == expected
    assert "UTC" in format_time(expected)


def test_local_time_uses_local_clock():
    local = datetime.fromtimestamp(NOW).replace(second=0)
    assert _read_time(local.isoformat(timespec="minutes", sep=" "), NOW) == local.timestamp()


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="requires changing the process time zone")
def test_daylight_saving_transition(monkeypatch):
    try:
        with monkeypatch.context() as scoped:
            scoped.setenv("TZ", "EST5EDT,M3.2.0/2,M11.1.0/2")
            time.tzset()
            assert local_instants(datetime(2027, 3, 14, 2, 30)) == ()
            assert len(local_instants(datetime(2027, 11, 7, 1, 30))) == 2
            with pytest.raises(ValueError, match="does not exist"):
                _read_time("2027-03-14 02:30", NOW)
            with pytest.raises(ValueError, match="occurs twice"):
                _read_time("2027-11-07 01:30", NOW)
            early = _read_time("2027-11-07 01:30-04:00", NOW)
            late = _read_time("2027-11-07 01:30-05:00", NOW)
            assert late - early == 3600
            assert "UTC-04:00" in format_time(early)
            assert "UTC-05:00" in format_time(late)
    finally:
        time.tzset()


def test_prompt_retries_invalid_start_and_finish():
    answers = iter(["nonsense", "2025-01-01 00:00", "in 15m", "1m", "2h"])
    messages = []
    window = prompt_window(100, ask_text=lambda *args: next(answers), info=messages.append, clock=lambda: NOW)
    assert window == Window(NOW + 900, NOW + 8100)
    assert any("has passed" in line for line in messages)
    assert any("at least 100 seconds" in line for line in messages)
    assert "UTC" in format_window(window)


def test_finish_goes_back_to_start():
    answers = iter(["2h", PromptBack(), "now", "1d"])

    def ask_text(*args):
        value = next(answers)
        if isinstance(value, Exception):
            raise value
        return value

    assert prompt_window(1, ask_text=ask_text, info=lambda _: None, clock=lambda: NOW) == Window(
        NOW, NOW + 86400
    )


def test_start_allows_return_to_settings():
    def back(*args):
        raise PromptBack()

    with pytest.raises(PromptBack):
        prompt_window(1, ask_text=back, info=lambda _: None, clock=lambda: NOW)


def test_default_window():
    assert prompt_window(
        1, ask_text=lambda _, default: default, info=lambda _: None, clock=lambda: NOW
    ) == Window(_next_ten_minutes(NOW), _next_ten_minutes(NOW) + 25 * 3600)


def test_next_ten_minute_default_rolls_into_next_day_and_year():
    now = datetime(2027, 12, 31, 23, 58, 47).timestamp()
    midnight = datetime(2028, 1, 1).timestamp()
    assert _next_ten_minutes(now) == midnight
    assert _next_ten_minutes(midnight) == midnight + 600


def test_clock_picker_uses_rounded_defaults_and_validates_edits():
    start = _next_ten_minutes(NOW)
    defaults = []

    def picker(label, default, validate):
        defaults.append((label, default))
        if label == "Start sending":
            with pytest.raises(ValueError, match="has passed"):
                validate(NOW - 1)
            with pytest.raises(ValueError, match="fits on the calendar"):
                validate(datetime.max.replace(tzinfo=timezone.utc).timestamp())
            chosen = default + 300
        else:
            with pytest.raises(ValueError, match="after the start"):
                validate(start + 300)
            with pytest.raises(ValueError, match="at least 100 seconds"):
                validate(start + 399)
            chosen = default
        validate(chosen)
        return chosen

    window = prompt_window(100, ask_text=None, info=None, picker=picker, clock=lambda: NOW)
    assert defaults == [
        ("Start sending", start),
        ("Finish by", start + 300 + 25 * 3600),
    ]
    assert window == Window(start + 300, start + 300 + 25 * 3600)


def test_clock_picker_preserves_start_when_going_back_from_finish():
    start = _next_ten_minutes(NOW)
    picked = iter((start + 300, PromptBack(), start + 600, start + 7200))
    defaults = []

    def picker(_, default, validate):
        defaults.append(default)
        value = next(picked)
        if isinstance(value, Exception):
            raise value
        validate(value)
        return value

    window = prompt_window(1, ask_text=None, info=None, picker=picker, clock=lambda: NOW)
    assert defaults == [start, start + 300 + 25 * 3600, start + 300, start + 600 + 25 * 3600]
    assert window == Window(start + 600, start + 7200)
