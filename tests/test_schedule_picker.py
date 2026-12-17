import time
from datetime import datetime, timedelta, timezone

import pytest
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from gformbot import schedule_picker
from gformbot.terminal import PromptBack

UP = "\x1b[A"
LEFT = "\x1b[D"
RIGHT = "\x1b[C"
SHIFT_TAB = "\x1b[Z"


def _pick(keys, start, validate=lambda stamp: None, **kwargs):
    with create_pipe_input() as pipe:
        pipe.send_text(keys)
        return schedule_picker.pick_time(
            "Start sending", start.timestamp(), validate, input=pipe, output=DummyOutput(), **kwargs
        )


def test_picker_arrows_tabs_and_typed_fields():
    start = datetime(2028, 1, 31, 11, 58)
    # January 31 to leap day, then back to February 28 by typing a non-leap year.
    keys = SHIFT_TAB + LEFT + UP + "\t2029" + RIGHT + UP + "\t04" + SHIFT_TAB + RIGHT + "\ta" + LEFT + UP
    actual = _pick(keys + "\r", start)
    assert datetime.fromtimestamp(actual) == datetime(2029, 2, 28, 0, 5)


def test_picker_waits_for_valid_input_and_keeps_selection():
    start = datetime(2028, 7, 11, 8, 50)
    checked = []

    def validate(stamp):
        checked.append(datetime.fromtimestamp(stamp))
        if len(checked) == 1:
            raise ValueError("Select a later start")

    # 0 is an invalid 12-hour clock value, then the window callback rejects 9 AM.
    result = _pick("0\r9\r" + UP + "\r", start, validate, no_color=True)
    assert checked == [start.replace(hour=9), start.replace(hour=10)]
    assert result == checked[-1].timestamp()


def test_repeating_minute_arrow_begins_to_accelerate(monkeypatch):
    monkeypatch.setattr(schedule_picker, "monotonic", lambda: 10.0)
    start = datetime(2028, 7, 11, 8, 50)
    result = _pick(RIGHT + UP * 9 + "\r", start)
    assert datetime.fromtimestamp(result) == start + timedelta(minutes=13)


@pytest.mark.parametrize("keys", ["\x1b", "1\x7f\x7f\x7f"])
def test_picker_returns_to_previous_prompt(keys):
    with pytest.raises(PromptBack):
        _pick(keys, datetime(2028, 7, 11, 8, 50))


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="requires changing the test process time zone")
def test_picker_rolls_over_dst_and_selects_repeated_offset(monkeypatch):
    try:
        with monkeypatch.context() as scoped:
            scoped.setenv("TZ", "EST5EDT,M3.2.0/2,M11.1.0/2")
            time.tzset()
            spring = _pick(UP + "\r", datetime(2027, 3, 14, 1, 30))
            assert datetime.fromtimestamp(spring) == datetime(2027, 3, 14, 3, 30)

            early = datetime(2027, 11, 7, 1, 30)
            late = _pick(RIGHT * 3 + UP + "\r", early)
            assert datetime.fromtimestamp(late, timezone.utc).hour == 6
            assert late - early.timestamp() == 3600
    finally:
        time.tzset()
