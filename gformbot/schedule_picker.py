"""An inline keyboard picker for local submission times."""

from __future__ import annotations

from calendar import month_abbr, monthrange
from datetime import datetime, timedelta, timezone
from time import monotonic

from prompt_toolkit.application import Application
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import FormattedTextControl, Layout, Window
from prompt_toolkit.output import ColorDepth
from prompt_toolkit.styles import Style

from .schedule_window import local_instants
from .terminal import PromptBack

_FIELDS = ("day", "month", "year", "hour", "minute", "period")
_WIDTHS = {"day": 2, "month": 2, "year": 4, "hour": 2, "minute": 2}
_LIMITS = {"month": (1, 12), "year": (1, 9999), "hour": (1, 12), "minute": (0, 59)}


class _TimeFields:
    def __init__(self, timestamp):
        self.position = _FIELDS.index("hour")
        self.digits = ""
        self.set_value(datetime.fromtimestamp(timestamp))

    def set_value(self, value, *, direction=0):
        instants = local_instants(value)
        # Arrow keys roll across skipped wall-clock times in the chosen direction.
        if direction and not instants:
            normalized = [datetime.fromtimestamp(value.replace(fold=fold).timestamp()) for fold in (0, 1)]
            value = (max if direction > 0 else min)(normalized)
            instants = local_instants(value)
        self.instants, self.value = instants, value
        self.position = min(self.position, len(self.fields) - 1)

    @property
    def fields(self):
        return (*_FIELDS, "offset") if len(self.instants) > 1 else _FIELDS

    @property
    def selected(self):
        return self.fields[self.position]

    def timestamp(self):
        self.commit()
        if not self.instants:
            raise ValueError("This local time is skipped when clocks change. Choose another time.")
        return self.instants[self.value.fold if len(self.instants) > 1 else 0]

    def move(self, direction):
        self.commit()
        self.position = (self.position + direction) % len(self.fields)

    def type_digit(self, digit):
        if width := _WIDTHS.get(self.selected):
            self.digits = (self.digits if len(self.digits) < width else "") + digit

    def commit(self):
        if not self.digits:
            return
        field = self.selected
        value = int(self.digits)
        if field == "day":
            low, high = 1, monthrange(self.value.year, self.value.month)[1]
        else:
            low, high = _LIMITS[field]
        if field == "year" and len(self.digits) != 4:
            raise ValueError("Enter a four-digit year.")
        if not low <= value <= high:
            raise ValueError(f"Enter a {field} between {low} and {high}.")
        if field == "hour":
            value = value % 12 + 12 * (self.value.hour >= 12)
        self.set_value(self._replace(field, value))
        self.digits = ""

    def _replace(self, field, value):
        fields = {field: value}
        if field in {"year", "month"}:
            current = self.value
            last_day = monthrange(fields.get("year", current.year), fields.get("month", current.month))[1]
            fields["day"] = min(current.day, last_day)
        return self.value.replace(**fields)

    def change_period(self, afternoon):
        if self.selected == "period":
            self.set_value(self.value.replace(hour=self.value.hour % 12 + 12 * afternoon))

    def adjust(self, direction, amount):
        self.commit()
        field, value = self.selected, self.value
        if field == "offset":
            self.set_value(value.replace(fold=1 - value.fold))
            return
        if field in {"hour", "minute"} and self.instants:
            seconds = 3600 if field == "hour" else 60
            self.set_value(datetime.fromtimestamp(self.timestamp() + seconds * amount * direction))
            return
        if field == "month":
            year, month = divmod(value.year * 12 + value.month - 1 + direction, 12)
            candidate = value.replace(
                year=year, month=month + 1, day=min(value.day, monthrange(year, month + 1)[1])
            )
        elif field == "year":
            candidate = self._replace(field, value.year + direction)
        elif field == "period":
            candidate = value.replace(hour=(value.hour + 12) % 24)
        else:
            unit = {"day": "days", "hour": "hours", "minute": "minutes"}[field]
            candidate = value + timedelta(**{unit: amount * direction})
        self.set_value(candidate, direction=direction)

    def display(self, label, *, finished):
        value = self.value
        parts = [
            ("class:label", f"{label}  "),
            ("class:context", f"{value:%a} "),
        ]

        def field(name, text):
            if not finished and name == self.selected:
                parts.append(("class:active", self.digits or text))
            else:
                parts.append(("", text))

        field("day", f"{value.day:02d}")
        parts.append(("", " "))
        field("month", month_abbr[value.month])
        parts.append(("", " "))
        field("year", f"{value.year:04d}")
        parts.append(("", "  "))
        field("hour", f"{value.hour % 12 or 12:02d}")
        parts.append(("", ":"))
        field("minute", f"{value.minute:02d}")
        parts.append(("", " "))
        field("period", "PM" if value.hour >= 12 else "AM")
        if self.instants:
            stamp = self.instants[value.fold if len(self.instants) > 1 else 0]
            offset = datetime.fromtimestamp(stamp, timezone.utc).astimezone().strftime("%z")
            parts.append(("", "  "))
            field("offset", f"UTC{offset[:3]}:{offset[3:]}")
        return parts


def pick_time(label, initial, validate, *, input=None, output=None, no_color=False):
    """Edit a populated local time, committing it only after validation."""
    fields = _TimeFields(initial)
    keys = KeyBindings()
    error = ""
    accepted = False
    backspace_at = None
    last_step = 0.0
    repeats = 0

    def render():
        if not accepted and app.is_done:
            return []
        parts = fields.display(label, finished=accepted)
        if not accepted:
            parts.append(
                (
                    "class:context",
                    "\n←/→ or Tab to move · ↑/↓ or type to edit · Enter to confirm · Esc to go back",
                )
            )
            if error:
                parts.append(("class:error", "\n" + error))
        return parts

    def edit(action, *args):
        nonlocal error, backspace_at
        backspace_at = None
        try:
            result = action(*args)
        except ValueError as exc:
            error = str(exc)
        except (OverflowError, OSError):
            error = "That date is outside the supported calendar."
        else:
            error = ""
            return result
        return None

    @keys.add("left")
    @keys.add("s-tab")
    @keys.add("right")
    @keys.add("tab")
    def move(event):
        edit(fields.move, -1 if event.key_sequence[0].key in {"left", "s-tab"} else 1)

    @keys.add("up")
    @keys.add("down")
    def adjust(event):
        nonlocal last_step, repeats
        now = monotonic()
        repeats = repeats + 1 if event.is_repeat and now - last_step < 0.14 else 0
        last_step = now
        # Use the terminal's normal repeat rate while tapping or starting a hold.
        amount = 5 if repeats >= 8 and fields.selected in {"day", "minute"} else 1
        edit(fields.adjust, 1 if event.key_sequence[0].key == "up" else -1, amount)

    @keys.add("<any>")
    def type_character(event):
        character = event.data.lower()
        if character in "0123456789" and len(character) == 1:
            edit(fields.type_digit, character)
        elif character in {"a", "p"}:
            edit(fields.change_period, character == "p")

    @keys.add("c-h")
    def backspace(event):
        nonlocal error, backspace_at
        if fields.digits:
            fields.digits = fields.digits[:-1]
            error = ""
            backspace_at = None
            return
        now = monotonic()
        if event.is_repeat and backspace_at is not None and now - backspace_at <= 0.65:
            event.app.exit(exception=PromptBack())
        else:
            backspace_at = now

    @keys.add("escape")
    def back(event):
        event.app.exit(exception=PromptBack())

    @keys.add("c-c")
    def abort(event):
        event.app.exit(exception=KeyboardInterrupt())

    @keys.add("c-d")
    def eof(event):
        event.app.exit(exception=EOFError())

    def validated_time():
        timestamp = fields.timestamp()
        validate(timestamp)
        return timestamp

    @keys.add("enter")
    def confirm(event):
        nonlocal accepted
        if (timestamp := edit(validated_time)) is not None:
            accepted = True
            event.app.exit(result=timestamp)

    content = FormattedTextControl(render, focusable=True, show_cursor=False)
    style = Style.from_dict(
        {
            "label": "bold #62d3dc",
            "active": "bold #0d221a bg:#79ddaf" if not no_color else "bold reverse",
            "context": "#a9b2bf",
            "error": "bold #ffaba2",
        }
    )
    app = Application(
        layout=Layout(Window(content, wrap_lines=True, dont_extend_height=True)),
        key_bindings=keys,
        style=style,
        color_depth=ColorDepth.DEPTH_1_BIT if no_color else None,
        input=input,
        output=output,
    )
    return app.run()
