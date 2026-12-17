"""A short guided workflow with the same operations available as CLI commands."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import uuid
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from time import time
from urllib.parse import unquote, urlsplit

import click
from rich.console import Console
from rich.panel import Panel
from rich.style import Style
from rich.table import Table
from rich.text import Text

from . import __version__
from .config import (
    DEFAULT_CONFIG_NAME,
    DEFAULT_LOG_NAME,
    RunConfig,
    clean_path,
    config_from_dict,
    config_from_schema,
    config_to_dict,
    load_config,
    save_config,
    validate_config,
)
from .terminal import (
    GenerationProgress,
    PromptBack,
    accent_choices,
    discard_pending_input,
    interactive_input,
    prompt_steps,
    run_prompt,
    wizard_navigation,
)

console = Console(highlight=False, safe_box=True)
_INQUIRER = interactive_input() and interactive_input(sys.stdout)
_CONTINUE_BATCHES = "Continue batches"
_MEDIA_LINKS = "Show media links"
_API_SETTINGS = "gformbot.api_settings"
_PARALLEL_SUBMISSION = "gformbot.parallel_submission"
_LOG_ANSWERS = "gformbot.log_answers"
_UPDATE_CHECK = "gformbot.update_check"
_STAR_PROMPT = "gformbot.star_prompt"
_REPO_URL = "https://github.com/yogeshkrishna/Gformbot_PublicRelease"
_STAR_MESSAGE = "| Make sure to star my repo and support me if you found it helpful!"
_STAR_ACTION = "| Star GFormBot"
_STAR_LINK = "here ↗"
_SERIAL_MODE = "One at a time (safest, submits in order)"
_PARALLEL_MODE = "Parallel (experimental, responses can arrive out of order)"
_SCHEDULED_MODE = "Scheduled (send over a time window)"
_SUBMISSION_MODES = {"serial": _SERIAL_MODE, "parallel": _PARALLEL_MODE, "scheduled": _SCHEDULED_MODE}
_START_ACCENTS = {"quick": "#d3a6ff", "new": "#6bd8a2"}


@dataclass
class MenuChoice:
    value: object
    name: str


def _choice(value, name):
    return MenuChoice(value, name)


def _ask_text(message, default="", *, completed=False, watch_clipboard=None):
    if _INQUIRER:
        from InquirerPy import get_style, inquirer

        options = {"instruction": f"(Enter for {default})"} if default else {}
        if completed:
            options["style"] = get_style(
                dict.fromkeys(("answermark", "answered_question", "answer"), "#9299a6"),
                style_override=False,
            )
            options["transformer"] = lambda value: value.strip() or default or "(skipped)"
        if watch_clipboard is not None and os.name == "nt":
            from prompt_toolkit.output import create_output

            # The Windows console has its own renderer. Supply it explicitly
            # so TERM=dumb does not replace the application running the watcher.
            options["output"] = create_output()
        prompt = inquirer.text(message=message, **options)
        if watch_clipboard is not None:
            _watch_clipboard(prompt, *watch_clipboard)
        value = run_prompt(prompt, typing=True)
        if value is None:
            raise click.Abort()
        return value.strip() or default
    prompt = f"{message} [{default}]" if default else message
    value = input(prompt if prompt.endswith("\n") else f"{prompt}: ").strip()
    return value or default


def _ask_confirm(message, default=False, *, completed=False, highlight_suffix=None):
    if _INQUIRER:
        from InquirerPy import get_style, inquirer

        options = {}
        if completed:
            options["style"] = get_style(
                dict.fromkeys(("answermark", "answered_question", "answer"), "#9299a6"),
                style_override=False,
            )
        prompt = inquirer.confirm(message=message, default=default, **options)
        if highlight_suffix and not console.no_color:
            render = prompt._session.message

            def highlight():
                parts = []
                for style, text in render():
                    if style == "class:question" and text.endswith(highlight_suffix):
                        parts.append((style, text.removesuffix(highlight_suffix)))
                        parts.append(("class:input", highlight_suffix))
                    else:
                        parts.append((style, text))
                return parts

            prompt._session.message = highlight
        value = run_prompt(prompt)
        if value is None:
            raise click.Abort()
        return value
    instruction = f" [{'Y/n' if default else 'y/N'}]: "
    while True:
        if highlight_suffix:
            text = Text(message.removesuffix(highlight_suffix))
            text.append(highlight_suffix, style="green")
            console.print(text.append(instruction), end="", soft_wrap=True)
            value = input().strip().lower()
        else:
            value = input(message + instruction).strip().lower()
        if not value:
            return default
        if value in {"y", "yes", "n", "no"}:
            return value in {"y", "yes"}
        console.print("Enter yes or no.")


def _ask_select(message, choices, default=None, *, media=None, star_prompt=False, links=None):
    if _INQUIRER:
        from InquirerPy import inquirer

        prompt = inquirer.select(
            message=message,
            choices=[{"value": c.value, "name": c.name} for c in choices],
            default=default,
            pointer=">",
        )
        if message == "Start":
            if not console.no_color:
                accent_choices(prompt, _START_ACCENTS)
            ctx = click.get_current_context(silent=True)
            if ctx is not None and _UPDATE_CHECK in ctx.meta:
                _attach_update_notice(prompt.application, ctx.meta)
        if media is not None and media.media and console.is_terminal and not console.legacy_windows:
            _attach_media(prompt.application, media)
        if links and console.is_terminal and not console.legacy_windows:
            _attach_choice_links(prompt, links)
        if star_prompt:
            if console.is_terminal and not console.legacy_windows:
                _attach_star_prompt(prompt.application)
            else:
                _print_star_prompt()
        value = run_prompt(prompt)
        if value is None:
            raise click.Abort()
        return value
    if star_prompt:
        _print_star_prompt()
    console.print(Text(message))
    for index, choice in enumerate(choices, 1):
        color = _START_ACCENTS.get(choice.value) if message == "Start" else None
        style = f"bold {color}" if color else ""
        console.print(
            Text(f"  {index}. {choice.name}" + (" (default)" if choice.value == default else ""), style=style)
        )
    while True:
        value = input("Enter number: ").strip()
        if not value and default is not None:
            return default
        if value.isdecimal() and 1 <= int(value) <= len(choices):
            return choices[int(value) - 1].value
        console.print(f"Enter a number between 1 and {len(choices)}.")


def _ask_number(message, default=1, min_val=1, max_val=500, *, completed=False):
    while True:
        options = {"completed": True} if completed else {}
        value = _ask_text(message, str(default), **options)
        if value.isdecimal() and min_val <= int(value) <= max_val:
            return int(value)
        console.print(f"Enter a whole number between {min_val} and {max_val}.")


def _print_banner():
    console.print(
        Panel.fit(
            f"[bold cyan]gformbot[/bold cyan] [dim]{__version__}[/dim]\nPrepare and submit Google Forms.",
            border_style="cyan",
        )
    )


def _print_welcome():
    message = Text.assemble(
        ("First time? ", "bold"),
        "Choose ",
        ("Start a new form", f"bold {_START_ACCENTS['new']}"),
        " and paste your public Google Form link.\n\n",
        ("Feeling stuck? ", "bold"),
        "Use ",
        ("gformbot --help", "bold bright_cyan"),
        " to figure your way out :)",
    )
    console.print(
        Panel(
            message,
            title=Text("Welcome to GFormBot!", style="bold cyan"),
            title_align="left",
            subtitle=Text(__version__, style="dim"),
            subtitle_align="right",
            border_style="cyan",
            padding=(1, 1),
            width=80,
        )
    )


def _section(title):
    console.rule(Text(title, style="bold cyan"))


def _info(message):
    console.print(Text(str(message), style="cyan"))


def _clipboard_readers():
    commands = []
    if sys.platform == "darwin":
        commands.append(("pbpaste",))
    elif sys.platform == "linux":
        if os.environ.get("WAYLAND_DISPLAY"):
            commands.append(("wl-paste", "--no-newline"))
        if os.environ.get("DISPLAY"):
            commands.extend(
                (("xclip", "-selection", "clipboard", "-out"), ("xsel", "--clipboard", "--output"))
            )
    for name, *args in commands:
        if executable := shutil.which(name):
            yield [executable, *args]


def _clipboard_text():
    if sys.platform == "win32":
        try:
            import pyperclip

            return pyperclip.paste()
        except Exception:
            return ""
    for command in _clipboard_readers():
        try:
            return subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                encoding="utf-8",
                timeout=0.3,
                check=True,
            ).stdout
        except (OSError, subprocess.SubprocessError, UnicodeError):
            continue
    return ""


def _clipboard_url():
    value = _clipboard_text().strip()
    if not value.isprintable():
        return None
    valid, _ = _validate_form_url(value)
    return value if valid else None


def _copy_to_clipboard(value):
    if os.name == "nt":
        commands, encoding = (("clip.exe",),), "utf-16"
    elif sys.platform == "darwin":
        commands, encoding = (("pbcopy",),), "utf-8"
    else:
        commands = (("wl-copy",), ("xclip", "-selection", "clipboard"), ("xsel", "--clipboard", "--input"))
        encoding = "utf-8"
    payload = value.encode(encoding)
    for name, *args in commands:
        if executable := shutil.which(name):
            try:
                subprocess.run(
                    [executable, *args],
                    input=payload,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                    check=True,
                )
            except (OSError, subprocess.SubprocessError):
                continue
            return True
    return False


class _ClipboardValue(Exception):
    """Switch an empty prompt to clipboard confirmation."""


def _watch_clipboard(prompt, read, previous):
    from asyncio import sleep, to_thread

    session = prompt._session
    buffer = session.default_buffer
    app = session.app

    async def check_clipboard():
        while not app.is_done:
            await sleep(0.25)
            if buffer.text:
                continue
            candidate = await to_thread(read)
            if candidate and candidate != previous and not buffer.text and not app.is_done:
                prompt.status["skipped"] = True
                app.exit(exception=_ClipboardValue(candidate))
                return

    app.pre_run_callables.append(lambda: app.create_background_task(check_clipboard()))


def _prompt_with_clipboard(ask, label, read, accept, *, completed=False):
    candidate = read() if _INQUIRER else None
    options = {"completed": True} if completed else {}
    while True:
        if candidate and _ask_confirm(
            f"Use the {label} in your clipboard? {candidate}",
            default=True,
            highlight_suffix=candidate,
            **options,
        ):
            if (accepted := accept(candidate)) is not None:
                return accepted
        try:
            while True:
                watch = (read, candidate) if _INQUIRER else None
                if (accepted := accept(ask(watch))) is not None:
                    return accepted
        except _ClipboardValue as found:
            candidate = found.args[0]


def _validate_form_url(url):
    from .inspector import clean_url

    try:
        clean_url(url)
        return True, None
    except ValueError as exc:
        return False, str(exc)


def _url_prompt(*, completed=False):
    options = {"completed": True} if completed else {}

    def accept(url):
        valid, message = _validate_form_url(url)
        if valid:
            return url
        console.print(Text(message, style="yellow"))
        return None

    return _prompt_with_clipboard(
        lambda watch: _ask_text("Paste your public Google Form link", watch_clipboard=watch, **options),
        "form URL",
        _clipboard_url,
        accept,
        completed=completed,
    )


def _show_form(config):
    from .validation import date_format, text_rules, time_format

    def destination(page):
        return "Submit" if page == 0 else f"Section {page}: {config.sections[page - 1]}"

    _section(config.form_title)
    if config.form_description:
        console.print(Text(config.form_description))
    first_question = 2 if config.questions and config.questions[0].entry_id == "emailAddress" else 1
    notes_by_question = {}
    for note in config.instructions:
        index = note["before_question"]
        if note["page"] == 1 and index <= first_question:
            if note["title"]:
                console.print(Text(note["title"], style="bold"))
            if note["description"]:
                console.print(Text(note["description"]))
        else:
            notes_by_question.setdefault(index, []).append(note)
    console.print()
    table = Table(show_lines=True, header_style="bold cyan", expand=True)
    table.add_column("Q", style="dim", no_wrap=True)
    table.add_column("Question / description", ratio=3)
    table.add_column("Type / required", ratio=1)
    table.add_column("Choices / rules", ratio=3)
    previous_page = None
    for q in config.questions:
        notes = notes_by_question.pop(q.index, [])

        def show_note(note):
            table.add_row(
                "",
                Text(note["title"] + ("\n" + note["description"] if note["description"] else "")),
                "Instructions",
                "",
            )

        for note in notes:
            if note["page"] != q.page:
                show_note(note)
        if q.page != previous_page:
            section = config.sections[q.page - 1] if q.page <= len(config.sections) else f"Section {q.page}"
            if config.section_next:
                section += " → " + destination(config.section_next[q.page - 1])
            table.add_row("", Text(section, style="bold cyan"), "", "")
            previous_page = q.page
        for note in notes:
            if note["page"] == q.page:
                show_note(note)
        details = "\n".join(
            option + (" → " + destination(q.branches[option]) if option in q.branches else "")
            for option in q.options
        )
        rules = []
        if q.min_select:
            rules.append(f"At least {q.min_select} selections")
        if q.max_select is not None:
            rules.append(f"At most {q.max_select} selections")
        if q.exclusive_options:
            rules.append("Choose alone: " + "; ".join(q.exclusive_options))
        if q.validation and q.qtype in ("text", "textarea"):
            try:
                rules.extend(rule.description for rule in text_rules(q))
            except ValueError:
                rules.append("Custom validation (not supported)")
        if q.qtype == "date":
            rules.append(date_format(q))
        if q.qtype in ("time", "duration"):
            rules.append(time_format(q))
        if q.qtype == "rating":
            rules.append("Icon: " + q.rating_icon)
        if q.grid_unique:
            rules.append("Each column can be used in only one row of this grid")
        if q.allow_other:
            rules.append('Other: use {"choices": [...], "other": "custom text"}')
        if rules:
            details += ("\n\n" if details else "") + "\n".join(rules)
        question = q.text + ("\n" + q.description if q.description else "")
        table.add_row(
            str(q.index),
            Text(question),
            Text(q.qtype + ("\nRequired" if q.required else "\nOptional")),
            Text(details or "Free text"),
        )
    console.print(table)
    for notes in notes_by_question.values():
        for note in notes:
            _info(note["title"] + ("\n" + note["description"] if note["description"] else ""))
    for issue in config.unsupported:
        console.print(Text(issue, style="yellow"))
    if config.media:
        if not (wizard_navigation.get() and _INQUIRER and console.is_terminal and not console.legacy_windows):
            console.print(_media_table(config))
        _info("If media matters to an answer, describe it in Extra instructions before generating.")


def _media_status(config):
    discovery = getattr(config, "_media_discovery", None)
    if discovery is None:
        return getattr(config, "_media_links", {}), False
    links, done = discovery.snapshot()
    return links, not done


def _media_table(config, *, plain_links=False, max_items=None):
    links, loading = _media_status(config)
    table = Table(title="Images and videos (in form order)")
    table.add_column("Section", no_wrap=True)
    table.add_column("Caption", no_wrap=not plain_links, overflow="ellipsis")
    table.add_column("Link", min_width=14, no_wrap=not plain_links, overflow="ellipsis")
    for asset in config.media[:max_items]:
        url, kind = links.get(asset["key"]), asset["kind"]
        if url:
            status = Text(
                url if plain_links else f"Open {kind}",
                style=Style(color="green", underline=True, link=url, meta={"media_key": asset["key"]}),
            )
        else:
            status = Text(
                "Loading…" if loading else "Unavailable", style="bright_black" if loading else "yellow"
            )
        table.add_row(str(asset["page"]), Text(asset["caption"] or kind.title()), status)
    return table


def _open_link(link):
    try:
        return click.launch(link) == 0
    except OSError:
        return False


def _prompt_links(app):
    import asyncio

    from prompt_toolkit.mouse_events import MouseButton, MouseEventType

    hovered = pressed = None
    launch_failed = False

    async def open_link(link):
        nonlocal launch_failed
        launch_failed = not await asyncio.to_thread(_open_link, link)
        app.invalidate()

    def on_mouse(event, key=None, link=None):
        nonlocal hovered, pressed
        if event.event_type == MouseEventType.MOUSE_MOVE:
            if hovered != key:
                hovered = key
                app.invalidate()
        elif event.event_type == MouseEventType.MOUSE_DOWN:
            pressed = key if event.button == MouseButton.LEFT and not event.modifiers else None
        elif event.event_type == MouseEventType.MOUSE_UP:
            activate = pressed is not None and pressed == key
            pressed = None
            if activate and not event.modifiers and event.button in {MouseButton.LEFT, MouseButton.NONE}:
                app.create_background_task(open_link(link))
        else:
            return NotImplemented

    return on_mouse, lambda: (hovered, launch_failed)


def _attach_prompt_header(app, render):
    from prompt_toolkit.filters import Always, IsDone
    from prompt_toolkit.layout import HSplit, Window
    from prompt_toolkit.layout.containers import ConditionalContainer
    from prompt_toolkit.layout.controls import FormattedTextControl

    window = Window(FormattedTextControl(render), dont_extend_height=True)
    app.layout.container = HSplit([ConditionalContainer(window, filter=~IsDone()), app.layout.container])
    app.renderer.mouse_support = Always()


def _attach_update_notice(app, meta):
    from asyncio import shield, wrap_future

    from prompt_toolkit.filters import Condition, IsDone
    from prompt_toolkit.layout import ConditionalContainer, HSplit, Window
    from prompt_toolkit.layout.controls import FormattedTextControl

    from .updates import upgrade_command

    check = meta[_UPDATE_CHECK]
    accent = "" if console.no_color else "fg:ansibrightblue"

    def ready():
        return check.done() and check.result() is not None

    def render():
        meta.pop(_UPDATE_CHECK, None)
        return [
            (accent, "[notice]"),
            ("", f" A new release of GFormBot is available: {__version__} -> {check.result()}\n"),
            (accent, "[notice]"),
            ("", f" To update, run: {upgrade_command()}"),
        ]

    async def refresh():
        await shield(wrap_future(check))
        if not ready():
            meta.pop(_UPDATE_CHECK, None)
        app.invalidate()

    notice = Window(FormattedTextControl(render), dont_extend_height=True, wrap_lines=True)
    app.layout.container = HSplit(
        [ConditionalContainer(notice, filter=Condition(ready) & ~IsDone()), app.layout.container]
    )
    app.pre_run_callables.append(lambda: app.create_background_task(refresh()))


def _attach_choice_links(prompt, links):
    from functools import partial

    app, control = prompt.application, prompt.content_control
    on_mouse, link_state = _prompt_links(app)

    def decorate(render):
        def render_choice(choice):
            key = choice["value"]
            parts = render(choice)
            url = links.get(key)
            handler = partial(on_mouse, key=key, link=url) if url else on_mouse
            hovered, _ = link_state()
            return [
                (style + (" underline reverse" if key == hovered else " underline"), text, handler)
                if url and text == choice["name"]
                else (style, text, on_mouse)
                for style, text in parts
            ]

        return render_choice

    control._get_normal_text = decorate(control._get_normal_text)
    control._get_hover_text = decorate(control._get_hover_text)

    def hint():
        _, launch_failed = link_state()
        message = (
            "Could not open the browser. Choose Show URLs to copy."
            if launch_failed
            else "Click a media link or select it with Enter."
        )
        return [("", message, on_mouse)]

    _attach_prompt_header(app, hint)


def _attach_media(app, config):
    """Render media inside the prompt layout so a redraw cannot swallow a key."""
    import asyncio
    from functools import partial

    from prompt_toolkit.formatted_text import FormattedText

    colors = {"green": "#6bd8a2", "yellow": "#e6bc68", "bright_black": "#9ca8b8"}
    on_mouse, link_state = _prompt_links(app)

    def render():
        hovered, launch_failed = link_state()
        size = app.output.get_size()
        limit = max(0, size.rows - 13)
        if not limit:
            return FormattedText([("", "Choose Show media links to see the direct URLs.\n")])
        table = _media_table(config, max_items=limit)
        fragments = []
        for segment in console.render(table, console.options.update(width=size.columns)):
            style = segment.style
            attrs = ""
            link = style.link if style else None
            key = style.meta["media_key"] if link else None
            if style and style.color and not console.no_color:
                if color := colors.get(style.color.name):
                    attrs = f"fg:{color}"
            if link:
                attrs += " underline"
                if key == hovered:
                    attrs += " reverse bold"
            fragments.append((attrs.strip(), segment.text, partial(on_mouse, key=key, link=link)))
        hint = (
            "Could not open the browser. Choose Show media links for direct URLs."
            if launch_failed
            else "Click Open image or Open video, or choose Show media links for the full list."
        )
        fragments.append(("", hint + "\n", on_mouse))
        return FormattedText(fragments)

    initial = _media_status(config)

    async def refresh():
        previous = initial
        while previous[1]:
            await asyncio.sleep(0.2)
            current = _media_status(config)
            if current != previous:
                app.invalidate()
            previous = current

    _attach_prompt_header(app, render)
    app.pre_run_callables.append(lambda: app.create_background_task(refresh()))


def _show_media_links(config):
    while True:
        links, loading = _media_status(config)
        choices = [
            _choice(
                asset["key"], f"Open {asset['kind']} · {asset['caption'] or 'Section ' + str(asset['page'])}"
            )
            for asset in config.media
            if asset["key"] in links
        ]
        if loading:
            choices.append(_choice("refresh", "Refresh links"))
        elif not links:
            _info("No media links are available for this form.")
            return
        choices.extend([_choice("copy", "Show URLs to copy"), _choice("back", "Back")])
        try:
            task = _ask_select("Media links", choices, default="back", links=links)
        except PromptBack:
            return
        if task == "back":
            return
        if task == "copy":
            console.print(_media_table(config, plain_links=True))
            return
        if task in links and not _open_link(links[task]):
            _info("Could not open the browser. Choose Show URLs to copy.")


def _attach_star_prompt(app):
    from functools import partial

    on_mouse, link_state = _prompt_links(app)
    open_repo = partial(on_mouse, key=_REPO_URL, link=_REPO_URL)

    def render():
        hovered, launch_failed = link_state()
        if launch_failed:
            return [("", f"{_STAR_MESSAGE}\n{_STAR_ACTION} at {_REPO_URL}")]
        style = "underline" if console.no_color else "fg:#6bd8a2 underline"
        if hovered:
            style += " reverse"
        return [
            ("", f"{_STAR_MESSAGE}\n{_STAR_ACTION} (", on_mouse),
            (style, _STAR_LINK, open_repo),
            ("", ")", on_mouse),
        ]

    _attach_prompt_header(app, render)


def _print_star_prompt():
    if not console.is_terminal or console.legacy_windows:
        _info(f"{_STAR_MESSAGE}\n{_STAR_ACTION} at {_REPO_URL}")
        return
    message = Text(f"{_STAR_MESSAGE}\n{_STAR_ACTION} (", style="cyan")
    message.append(_STAR_LINK, style=Style(underline=True, link=_REPO_URL))
    console.print(message.append(")"))


def _run_inspect(url, *, display=True):
    from .access import require_public_form
    from .inspector import inspect_form

    if display:
        with console.status("Reading form..."):
            schema = inspect_form(url)
    else:
        schema = inspect_form(url)
    require_public_form(schema)
    config = config_from_schema(schema)
    if display:
        config._media_links = schema.media_links
        document = getattr(schema, "_media_document", "")
        if config.media and document and (_INQUIRER or wizard_navigation.get()):
            from .media import MediaDiscovery

            config._media_discovery = MediaDiscovery(config, document, schema.media_links).start()
        try:
            _show_form(config)
        except BaseException:
            _stop_media_discovery(config)
            raise
    return config


def _stop_media_discovery(config):
    discovery = getattr(config, "_media_discovery", None)
    if discovery is not None:
        discovery.close()
        config._media_links, _ = discovery.snapshot()
        del config._media_discovery


class FileSelectionCancelled(Exception):
    """Return to response-source selection after closing the file picker."""


class GenerationDeferred(Exception):
    """Return to Start with the AI draft saved."""


def _csv_path(value, *, clipboard=False):
    if not value or (clipboard and not value.isprintable()):
        return None
    # Preserve literal paths before trying shell escaping or environment expansion.
    names = [value]
    if os.name != "nt":
        try:
            words = shlex.split(value)
        except ValueError:
            words = []
        if len(words) == 1 and words[0] != value:
            names.append(words[0])
    for name in names:
        for convert in (Path, clean_path):
            try:
                path = convert(name)
                # Only inspect local paths automatically. Network paths can still be typed.
                if clipboard and str(path).startswith(("\\\\", "//")):
                    continue
                if path.suffix.lower() == ".csv" and path.is_file():
                    return path
            except (OSError, RuntimeError, ValueError):
                continue
    return None


def _clipboard_csv():
    value = _clipboard_text().strip()
    if "://" in value:
        return None
    path = _csv_path(value, clipboard=True)
    return str(path) if path is not None and str(path).isprintable() else None


def _select_csv(title="Choose response CSV"):
    from . import file_picker

    can_browse = file_picker.available()

    def ask(watch):
        parts = ["Paste a CSV path"]
        if sys.platform == "darwin":
            parts.append("drag a file from Finder")
        if can_browse:
            parts.append("press Enter to browse")
        message = ", ".join(parts[:-1] + [f"or {parts[-1]}"]) if len(parts) > 1 else parts[0]
        return _ask_text(message, **({"watch_clipboard": watch} if watch is not None else {}))

    def accept(selected):
        nonlocal can_browse
        if not selected and can_browse:
            try:
                selected = file_picker.pick_csv(title)
            except file_picker.PickerUnavailable as exc:
                can_browse = False
                _info(f"{exc} Paste a CSV path instead.")
                return None
            if selected is None:
                raise FileSelectionCancelled()
        if (path := _csv_path(selected)) is not None:
            try:
                return path.resolve()
            except (OSError, RuntimeError):
                pass
        _info("Choose an existing .csv file.")
        return None

    return _prompt_with_clipboard(ask, "CSV path", _clipboard_csv, accept)


def _mapping(config, headers, *, preview=True):
    from .generator import map_columns
    from .routing import Routing

    proposed = None
    try:
        proposed = map_columns(config, headers, mapping={}, allow_missing_required=True)
    except ValueError as exc:
        console.print(Text(str(exc), style="yellow"))
    if proposed is not None:
        matched = {value for value in proposed.values() if value is not None}
        if not matched:
            raise ValueError(
                "No CSV headers match this form. Use question titles, Q numbers (such as Q1), "
                "or entry IDs (such as entry.123)."
            )
        complete = len(matched) == len(proposed)
        if preview or not complete:
            table = Table(title="Match CSV columns to questions", header_style="bold cyan")
            table.add_column("Question")
            table.add_column("CSV column")
            for q in config.questions:
                table.add_row(Text(q.text), Text(proposed[q.index] or "(no matching column)"))
            console.print(table)
        unused = [header for header in headers if header not in matched]
        if unused:
            _info("Unused CSV columns: " + ", ".join(unused))
        if complete:
            return proposed
    conditional = Routing(config).enabled
    if proposed is not None:
        choices = [_choice("map", "Choose which CSV column answers each question")]
        if not any(
            q.required and proposed[q.index] is None and (not conditional or q.page == 1)
            for q in config.questions
        ):
            choices.append(_choice("blank", "Leave unmatched optional or skipped answers blank"))
        choices.append(_choice("back", "Choose another way to get answers"))
        choice = _ask_select(
            "Some questions have no matching CSV column",
            choices,
            default="map",
        )
        if choice == "blank":
            return proposed
        if choice == "back":
            raise FileSelectionCancelled()
    mapping = {}
    used = set()
    for q in config.questions:
        candidates = [
            h
            for h in headers
            if h.casefold().strip() in {q.text.casefold().strip(), f"q{q.index}", f"entry.{q.entry_id}"}
        ]
        if len(candidates) == 1 and candidates[0] not in used:
            column = candidates[0]
        else:
            choices = [_choice(h, h) for h in headers if h not in used]
            if not q.required or (conditional and q.page != 1):
                choices.insert(0, _choice("__blank__", "Leave blank"))
            if not choices:
                raise ValueError(f"Q{q.index}: no source column is available.")
            column = _ask_select(f"Which CSV column answers Q{q.index}: {q.text}?", choices)
            if column == "__blank__":
                column = None
        mapping[q.index] = column
        if column is not None:
            used.add(column)
    return map_columns(config, headers, mapping)


def _import_profiles(config, path, *, preview=True):
    from .generator import CheckboxRepairError, read_pool, reference_profiles
    from .validation import AmbiguousDateError

    pool = read_pool(path)
    mapping = _mapping(config, pool[0], preview=preview)
    repair = False
    while True:
        changes = []
        try:
            profiles = reference_profiles(config, pool, mapping=mapping, repair=repair, changes=changes)
        except AmbiguousDateError as exc:
            console.print(Text(str(exc), style="yellow"))
            config.csv_date_order = _ask_select(
                "Date order in this CSV",
                [
                    _choice("mdy", "Month/day/year (e.g. 10/15/2023)"),
                    _choice("dmy", "Day/month/year (e.g. 15/10/2023)"),
                ],
            )
            continue
        except CheckboxRepairError as exc:
            if repair:
                raise
            console.print(Text(str(exc), style="yellow"))
            if not _ask_confirm(
                "Fix repeated checkbox choices, choices that must be picked alone, and too many selections? Each change will be listed."
            ):
                raise click.Abort() from None
            repair = True
            continue
        for change in changes:
            console.print(Text(change, style="yellow"))
        config.pool_column_map = mapping
        config._repairs = changes
        return profiles


def _reference_prompt(config, required=False):
    while required or _ask_confirm("Use an existing CSV as a guide?"):
        try:
            path = _select_csv("Choose reference CSV")
            return _import_profiles(config, path)
        except PromptBack:
            if required:
                raise
    return None


def _generate(config, reference=None, instructions="", **options):
    _stop_media_discovery(config)
    from .ai import GenerationError
    from .chatgpt_http import ChatHTTPError
    from .generation import Generation, ReviewBlockedError

    draft = options.get("draft")
    selected, key = _api_settings()
    if key is not None:
        options["key_guard"] = key.guard
    api = selected
    if draft is not None:
        from .api_options import ApiOptions

        saved = draft.options
        api = ApiOptions.from_dict(saved["api"]) if "api" in saved else None
    if api is not None:
        options["api_options"] = api
        if selected is not None and selected.credential_scope == api.credential_scope:
            options["api_key"] = key
    if draft is None:
        instructions, observations = _media_instructions(instructions)
        if observations:
            from .generation_quality import Quality

            policy = dict(options.get("policy") or {})
            explicit = Quality(config, policy, reference).evidence if "evidence" in policy else {}
            policy["evidence"] = {**observations, **{str(key): value for key, value in explicit.items()}}
            options["policy"] = policy

    options.setdefault("status", _info)
    options.setdefault(
        "on_wait", lambda seconds: _info(f"ChatGPT is slowing requests. Waiting {seconds:.1f}s.")
    )
    live = console.is_terminal and not console.is_dumb_terminal and interactive_input(console.file)
    if api is None:
        _info(
            "Generating with ChatGPT over HTTPS. Form context, instructions, and reference examples will be sent as text."
        )
    else:
        notice = (
            f"Using {api.spec.label} ({api.model}). Form context, instructions, and guide examples may be sent to "
            f"{urlsplit(api.url).netloc}. Requests can incur charges."
        )
        if key is not None:
            key.guard(notice)
        _info(notice)
    guided = wizard_navigation.get()
    while True:
        attempt = options.copy()
        draft = attempt.get("draft")
        saved = draft.generation_progress()[0] if draft is not None else 0
        view = GenerationProgress(console, config.count, saved=saved, live=live, report=attempt["status"])
        attempt.setdefault("progress", view.answers)
        attempt["phase_progress"] = view.phase
        if live:
            attempt["stage_progress"] = view.update
        job = Generation(config, reference, instructions, **attempt)
        try:
            with view:
                return job.run()
        except (ValueError, OSError, KeyboardInterrupt) as exc:
            draft = job.draft
            if draft is not None and isinstance(exc, ReviewBlockedError):
                _info(
                    f"Draft saved ({draft.progress_label()}). Open {_CONTINUE_BATCHES} from Start to find it."
                )
                if guided:
                    _info(str(exc))
                    raise GenerationDeferred() from None
                raise
            if guided and draft is not None and not isinstance(exc, KeyboardInterrupt):
                _info(f"Generation paused. {exc}")
                try:
                    choice = _ask_select(
                        f"Draft saved ({draft.progress_label()})",
                        [
                            _choice("continue", "Continue this batch"),
                            _choice("later", "Back to Start (keep draft)"),
                        ],
                        default="later",
                    )
                except PromptBack:
                    choice = "later"
                if choice == "continue":
                    options.update(draft=draft, partials=draft.partials)
                    reference, instructions = draft.reference, draft.instructions
                    continue
                _info(f"Draft kept in {_CONTINUE_BATCHES}.")
                raise GenerationDeferred() from None
            if draft is not None:
                _info(
                    f"Draft saved ({draft.progress_label()}). Open {_CONTINUE_BATCHES} from Start to continue."
                )
                if not guided:
                    path = str(draft.path)
                    quoted = "'" + path.replace("'", "''") + "'" if os.name == "nt" else shlex.quote(path)
                    click.echo(f"gformbot prepare --resume {quoted}")
            if (
                isinstance(exc, ChatHTTPError)
                or isinstance(exc, GenerationError)
                and exc.provider_error is not None
            ):
                _info("To continue with your own answers, use --data with a CSV or saved response JSON.")
            raise


def _configure_weights(config):
    for q in config.questions:
        if not q.options:
            continue
        console.print(Text(f"Q{q.index}: {q.text}", style="bold"))
        weights = []
        for index, option in enumerate(q.options):
            default = q.weights[index] if q.weights else 1
            while True:
                try:
                    value = float(
                        _ask_text(f"Chance for {option} (higher = picked more often)", str(default))
                    )
                    import math

                    if math.isfinite(value) and value >= 0:
                        weights.append(value)
                        break
                except ValueError:
                    pass
                console.print("Enter a finite nonnegative number.")
        if not any(weights):
            raise ValueError(f"Q{q.index}: at least one option needs a positive weight.")
        q.weights = weights


def _available_path(value):
    path = clean_path(value)
    number = 2
    candidate = path
    while candidate.exists():
        candidate = path.with_name(f"{path.stem}-{number}{path.suffix}")
        number += 1
    return candidate


def _finish_generation_draft(config):
    draft = getattr(config, "_generation_draft", None)
    if draft is not None:
        try:
            draft.finish()
        except (OSError, ValueError) as exc:
            _info(f"Could not remove the finished generation draft: {exc}")
    config._generation_draft = None


def _save_plan(
    config, answers, path=None, source="prepared", *, cleanup_on_success=True, artifacts=None, warmup=None
):
    from .generator import validate_answer
    from .inspector import schema_fingerprint
    from .routing import Routing

    if len(answers) != config.count:
        raise ValueError("Prepared response count does not match the requested count.")
    routes = Routing(config)
    if warmup is None:
        answers = [validate_answer(config, answer, routing=routes) for answer in answers]
    else:
        from itertools import islice

        ready_at = (9 * len(answers) + 9) // 10
        checked = (validate_answer(config, answer, routing=routes) for answer in answers)
        answers = list(islice(checked, ready_at))
        warmup()
        answers.extend(checked)
    target = clean_path(path) if path else _available_path("gformbot-responses.json")
    if target.exists():
        raise ValueError(f"Output already exists: {target}. Choose a different filename.")
    if config.pool_file and target.resolve() == clean_path(config.pool_file).resolve():
        raise ValueError("A plan cannot overwrite the source CSV.")
    from .artifacts import describe, digest, is_temporary_plan

    if artifacts is not None:
        files = describe(artifacts, target.parent)
    else:
        directory, files = getattr(config, "_generated_artifacts", (target.parent.resolve(), []))
        if directory != target.parent.resolve():
            raise ValueError("Generated CSV and response plan must share an output directory.")

    draft = getattr(config, "_generation_draft", None)
    payload = {
        "schema_version": 2 if config.media or any(q.allow_other for q in config.questions) else 1,
        "kind": "gformbot-run",
        "created_at": datetime.now().astimezone().isoformat(),
        "form_fingerprint": schema_fingerprint(config),
        "config": config_to_dict(config),
        "batch_id": draft.identity if draft is not None else uuid.uuid4().hex,
        "source": source,
        "repairs": getattr(config, "_repairs", []),
        **(
            {"quality_warnings": config._quality_warnings}
            if getattr(config, "_quality_warnings", None)
            else {}
        ),
        "responses": answers,
        "cleanup_on_success": cleanup_on_success,
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    from .locking import file_lock
    from .state import Journal, atomic_json, batch_id

    while True:
        with file_lock(target, timeout=5):
            if target.exists():
                if path is not None:
                    raise ValueError(f"Output already exists: {target}. Choose a different filename.")
                target = _available_path("gformbot-responses.json")
                continue
            owner = target.resolve()
            payload["owner_path"] = str(owner)
            atomic_json(target, payload)
            config._plan_digest = digest(target)
            if is_temporary_plan(owner, payload):
                try:
                    Journal(batch_id(payload)).record_plan_files(owner, files)
                except ValueError as exc:
                    _info(f"{exc}. Saved response files will be kept.")
            config.__dict__.pop("_generated_artifacts", None)
            if not _remember_plan(target):
                config._generation_draft = None
            break
    _finish_generation_draft(config)
    _info(f"Answers saved: {target.resolve()}")
    return target


def _remember_plan(path):
    from .previews import remember

    try:
        remember(path)
    except OSError as exc:
        _info(f"Could not add this plan to Continue batches: {exc}. Use the saved file with --data.")
        return False
    return True


def _finish_plan(path, expected_digest, keep_files=False):
    if keep_files:
        _info(f"Saved response files kept: {clean_path(path).resolve()}")
        return
    from .artifacts import cleanup

    removed, preserved = cleanup(path, expected_digest)
    if removed:
        _info("Removed completed response files: " + ", ".join(p.name for p in removed))
    if preserved:
        _info(
            "Kept changed, inaccessible, or unverified response files: "
            + ", ".join(str(p) for p in preserved)
        )


def _next_action(count):
    label = "Submit 1 response" if count == 1 else f"Submit {count} responses"
    return _ask_select(
        "What next?",
        [
            _choice("submit", label),
            _choice("edit", "Review or edit responses"),
            _choice("submission", "Configure submission"),
            _choice("export", "Export remaining responses as CSV"),
            _choice("back", "Back to start"),
        ],
        default="submit",
    )


def _quality_warnings(payload, pending):
    warnings = payload.get("quality_warnings", [])
    if not isinstance(warnings, list) or any(
        not isinstance(item, dict)
        or type(item.get("response")) is not int
        or not 1 <= item["response"] <= len(payload["responses"])
        or type(item.get("question")) is not int
        or not isinstance(item.get("reason"), str)
        for item in warnings
    ):
        raise ValueError("The saved AI quality warnings are invalid. Prepare a new batch.")
    return [item for item in warnings if item["response"] in pending]


def _show_quality_warnings(warnings):
    if warnings:
        console.print(Text(f"AI flagged {len(warnings)} answer(s) for review.", style="yellow"))
        for item in warnings:
            _info(f"Response {item['response']}, Q{item['question']}: {item['reason']}")


def _load_plan(path):
    try:
        snapshot = clean_path(path).read_bytes()
        payload = json.loads(snapshot.decode("utf-8-sig"))
        config, answers, _ = _validate_plan_snapshot(snapshot, payload)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"Cannot load response plan {path}: {exc}") from exc
    return config, answers


def _matching_local_config(config):
    from .inspector import schema_fingerprint

    path = Path(DEFAULT_CONFIG_NAME)
    if path.is_file():
        saved = load_config(path)
        if schema_fingerprint(saved) == schema_fingerprint(config):
            return saved
    return None


def _validate_plan_snapshot(snapshot, payload):
    from .generator import validate_answer
    from .inspector import schema_fingerprint
    from .routing import Routing
    from .state import Journal, batch_id

    if payload.get("schema_version") not in (1, 2) or payload.get("kind") != "gformbot-run":
        raise ValueError("Unknown response plan format.")
    config = config_from_dict(payload["config"], log_file=DEFAULT_LOG_NAME)
    config._plan_digest = hashlib.sha256(snapshot).hexdigest()
    config._instructions_known = "instructions" in payload["config"]
    if schema_fingerprint(config) != payload["form_fingerprint"]:
        raise ValueError("The plan's form schema was changed; prepare a fresh plan.")
    routes = Routing(config)
    answers = [validate_answer(config, answer, routing=routes) for answer in payload["responses"]]
    if len(answers) != config.count:
        raise ValueError("The saved response count is inconsistent.")
    requested = payload.get("requested_count", config.count)
    if type(requested) is not int or not config.count <= requested <= config.max_runs:
        raise ValueError("The saved requested response count is invalid.")
    config._requested_count = requested
    submitted = payload.get("submitted_indices", [])
    if (
        not isinstance(submitted, list)
        or any(type(i) is not int or not 1 <= i <= config.count for i in submitted)
        or len(set(submitted)) != len(submitted)
    ):
        raise ValueError("The saved submission progress is invalid.")

    identity = batch_id(payload)
    config._batch_identity = identity
    journal_states = Journal(identity).states()
    config._submitted_indices = sorted(
        set(submitted) | {i for i, state in journal_states.items() if state == "confirmed"}
    )
    config._outcomes = journal_states
    config._submission_started = payload.get("submission_started") is True
    config._quality_warnings = _quality_warnings(
        payload, set(range(1, len(answers) + 1)) - set(config._submitted_indices)
    )
    return config, answers, identity


def _track_plan(config, answers, path, expected_digest, *, interactive=None, session=None):
    from .state import Session, UncertainSubmission

    if session is None:
        path = clean_path(path)
        session = Session(path, json.loads(path.read_text(encoding="utf-8-sig")), expected_digest)
    for index in session.uncertain():
        if interactive is False or not interactive_input():
            raise UncertainSubmission(
                f"Response {index} has an uncertain previous outcome. Reopen this batch interactively to resolve it before retrying."
            )
        _info(f"Response {index} may already have been submitted. Check Google Forms before choosing.")
        choice = _ask_select(
            "Was this response already submitted?",
            [
                _choice("cancel", "Go back without retrying"),
                _choice("yes", "I checked: it was submitted (skip it)"),
                _choice("no", "I checked: it was not submitted (try again)"),
            ],
            default="cancel",
        )
        if choice == "cancel":
            raise PromptBack()
        session.reconcile(index, choice == "yes")
    if not session.ids and interactive is False:
        raise ValueError(
            "Every response in this batch was already confirmed submitted. Return to Start or create a new batch."
        )
    warnings = _quality_warnings(session.payload, set(session.ids))
    if warnings:
        if interactive is False:
            raise ValueError(
                "This batch has AI quality warnings and was kept. "
                f"Open {_CONTINUE_BATCHES} in the wizard to review it before submitting."
            )
        _show_quality_warnings(warnings)
        if not _ask_confirm("Submit these answers after reviewing the warnings?"):
            raise PromptBack()
    config.count = len(session.ids)
    config._submitted_indices = sorted(session.confirmed)
    config._session = session
    config._plan_digest = session.digest

    def record(index):
        session.confirm(index)
        config._plan_digest = session.digest

    config._record_submission = record
    if session.confirmed:
        _info(f"Skipping {len(session.confirmed)} confirmed response(s); {config.count} remain.")
    return [answers[i - 1] for i in session.ids]


@contextmanager
def _locked_submission(config, answers, path, *, interactive=None):
    from .artifacts import digest
    from .state import Session
    from .usage_reporting import schedule

    path = clean_path(path)
    expected = getattr(config, "_plan_digest", None) or digest(path)
    with Session.open_for_submission(path, expected) as session:
        try:
            yield _track_plan(config, answers, path, expected, interactive=interactive, session=session)
        finally:
            schedule()


def _show_answer(answer, config, index=1, *, sample=False):
    from .answers import display_value
    from .routing import Routing

    active = Routing(config).active(answer)
    table = Table(
        title=f"Sample response — {index}" if sample else f"Prepared response {index}",
        header_style="bold cyan",
        show_lines=True,
    )
    table.add_column("Q", style="dim")
    table.add_column("Question", ratio=2)
    table.add_column("Answer", ratio=3)
    questions = config.questions[:12] if sample else config.questions
    for q in questions:
        value = answer[q.index]
        text = display_value(value)
        if sample and len(text) > 240:
            text = text[:237] + "…"
        display = (
            (text or "(blank)") if q.index in active else ((text + " (not used)") if text else "(skipped)")
        )
        table.add_row(str(q.index), Text(q.text), Text(display))
    console.print(table)
    if sample and len(config.questions) > len(questions):
        _info("Sample shortened. Open Review or edit responses to see every answer.")


def _pending_preview(config, answers):
    done = set(getattr(config, "_submitted_indices", []))
    remaining = [(i, row) for i, row in enumerate(answers, 1) if i not in done]
    skipped = getattr(config, "_requested_count", len(answers)) - len(answers)
    _info(
        f"{len(remaining)} responses ready"
        + (f" · {len(done)} already submitted" if done else "")
        + (f" · {skipped} skipped during generation" if skipped else "")
    )
    if remaining:
        index, row = remaining[0]
        _show_answer(row, config, index, sample=True)
    _show_quality_warnings(
        [warning for warning in getattr(config, "_quality_warnings", []) if warning["response"] not in done]
    )


def _edit_batch(config, answers, path):
    from .artifacts import digest
    from .editor import review
    from .locking import file_lock
    from .state import Journal, atomic_json, batch_id

    path = clean_path(path)
    expected = digest(path)
    log_file = config.log_file
    config, answers = _load_plan(path)
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    journal = Journal(batch_id(payload))
    confirmed = set(config._submitted_indices)

    def statuses():
        outcomes = journal.states()
        return [
            "confirmed"
            if i in confirmed or outcomes.get(i) == "confirmed"
            else "uncertain"
            if outcomes.get(i) in {"attempted", "reviewing", "uncertain"}
            else "ready"
            for i in range(1, len(answers) + 1)
        ]

    def save(edits):
        with file_lock(path, timeout=5):
            if digest(path) != expected:
                raise ValueError("The response file changed. Close the editor and reopen the batch.")
            journal.edit(payload, edits, lambda data: atomic_json(path, data))

    _info("Opening the local response editor. Finish in the editor to return here.")
    review(config, answers, save, statuses)
    current, rows = _load_plan(path)
    current.log_file = log_file
    return current, rows, path


def _ask_schedule_window(count, window=None):
    from .schedule_window import prompt_window

    if window is not None:
        if window.end - max(window.start, time()) >= count:
            return window
        _info("There's too little time left in that window. Choose a new schedule.")
    if _INQUIRER:
        from functools import partial

        from .schedule_picker import pick_time

        picker = partial(pick_time, no_color=console.no_color)
        return prompt_window(count, ask_text=_ask_text, info=_info, picker=picker)
    return prompt_window(count, ask_text=_ask_text, info=_info)


def _start_scheduled_worker():
    from .scheduled import ensure_worker

    try:
        return ensure_worker()
    except (OSError, ValueError) as exc:
        _info(f"Could not start scheduled submissions: {exc}")
        _info(f"Reopen GFormBot to retry, or check {_CONTINUE_BATCHES}.")
        return False


def _schedule_wizard_plan(config, answers, path, *, window, keep_files, automatic):
    from .schedule_window import Window, format_window
    from .scheduled import enqueue

    with _locked_submission(config, answers, path, interactive=False if automatic else None) as remaining:
        if not remaining:
            _info("All responses in this batch are already confirmed.")
            return
        window = _ask_schedule_window(len(remaining), window)
        job = enqueue(config._session, config, window, keep_files=keep_files)
    responses = "1 response" if len(remaining) == 1 else f"{len(remaining)} responses"
    _info(f"Scheduled {responses} for {format_window(Window(job.start_at, job.end_at))}.")
    if _start_scheduled_worker():
        _info("You can close this terminal. GFormBot will send the responses during that window.")
    _info(f"To check progress or cancel, open {_CONTINUE_BATCHES}.")


def _submit_wizard_plan(
    config, answers, path, *, keep_files=False, automatic=False, preview=None, mode=None, window=None
):
    try:
        if mode == "scheduled":
            _schedule_wizard_plan(
                config, answers, path, window=window, keep_files=keep_files, automatic=automatic
            )
            return
        with _locked_submission(config, answers, path, interactive=False if automatic else None) as remaining:
            if remaining:
                save_config(config, DEFAULT_CONFIG_NAME)
                options = {"preview": preview} if preview is not None else {}
                if mode is not None:
                    options["parallel"] = mode == "parallel"
                finished = _run_submit(config, answers=remaining, compact=automatic, **options)
            else:
                from .execution import submission_counts

                counts = submission_counts(config, len(config._submitted_indices), len(answers))
                _info(f"Finished: {counts}.")
                finished = True
            _finish_plan(path, config._plan_digest, keep_files=keep_files or finished is False)
            if remaining:
                _offer_star(config, len(answers), finished)
    except (OSError, ValueError) as exc:
        _info(f"Could not finish submission: {exc}")
        _info(f"Open {_CONTINUE_BATCHES} from Start to continue.")


def _start_submission_warmup(config, count, connections, *, quick=False):
    from .submission_wave import SubmissionWarmup

    preview = SubmissionWarmup(config, count, quick=quick)
    connections.callback(preview.close)
    return preview


def _manage_batch(config, answers, path, *, keep_files=False):
    _pending_preview(config, answers)
    mode, window = None, None
    if _current_submission_mode() == "scheduled":
        _info("Scheduled submission is selected. Submit opens the time window for this batch.")
    with ExitStack() as connections:
        preview = None
        while True:
            done = set(getattr(config, "_submitted_indices", []))
            remaining = len(answers) - len(done)
            current = mode or _current_submission_mode()
            if preview is None and remaining > 1 and current == "parallel":
                preview = _start_submission_warmup(config, remaining, connections)
            action = _next_action(remaining)
            if action == "submission":
                try:
                    selected = _choose_submission_mode(current)
                    if selected is not None:
                        if current != selected:
                            connections.close()
                            preview = None
                        window = _ask_schedule_window(remaining) if selected == "scheduled" else None
                        mode = selected
                        if window is None:
                            _info(f"Submission mode for this batch is {_SUBMISSION_MODES[mode]}.")
                        else:
                            from .schedule_window import format_window

                            _info(f"Submission window for this batch is {format_window(window)}.")
                except PromptBack:
                    pass
                continue
            if action == "back":
                _info(f"Answers kept: {clean_path(path).resolve()}")
                _info(f"Open {_CONTINUE_BATCHES} from Start to continue.")
                return
            if action == "export":
                from .generator import write_csv

                target = _available_path("gformbot-export.csv")
                done = set(getattr(config, "_submitted_indices", []))
                try:
                    write_csv(config, [row for i, row in enumerate(answers, 1) if i not in done], target)
                except (OSError, ValueError) as exc:
                    _info(f"Could not export responses: {exc}")
                    continue
                _info(f"Export saved: {target.resolve()}")
                continue
            if action == "edit":
                connections.close()
                preview = None
                try:
                    config, answers, path = _edit_batch(config, answers, path)
                except (OSError, ValueError) as exc:
                    _info(f"Could not review responses: {exc}")
                    continue
                _pending_preview(config, answers)
                continue
            try:
                options = {"mode": mode} if mode is not None else {}
                if current == "scheduled":
                    options = {"mode": current, "window": window}
                _submit_wizard_plan(config, answers, path, keep_files=keep_files, preview=preview, **options)
            except PromptBack:
                connections.close()
                preview = None
                log_file = config.log_file
                config, answers = _load_plan(path)
                config.log_file = log_file
                continue
            return


@dataclass(frozen=True)
class RunUI:
    _info: Callable
    _section: Callable
    console: Console


def _run_ui():
    return RunUI(_info, _section, console)


def _runner(config, answers):
    from .execution import Runner

    config._log_answers = _log_answers_enabled()
    return Runner(config, answers, _run_ui(), getattr(config, "_session", None))


def _log_answers_enabled():
    ctx = click.get_current_context(silent=True)
    return bool(ctx and ctx.meta.get(_LOG_ANSWERS))


def _submission_mode_path():
    from .previews import index_path

    return index_path().with_name("submission-mode.json")


def _saved_submission_mode():
    try:
        settings = json.loads(_submission_mode_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "parallel"
    except (OSError, ValueError, RecursionError):
        return "serial"
    for mode in _SUBMISSION_MODES:
        if settings == {"mode": mode}:
            return mode
    return "serial"


def _saved_parallel_mode():
    return _saved_submission_mode() == "parallel"


def _current_submission_mode():
    ctx = click.get_current_context(silent=True)
    if ctx is not None and _PARALLEL_SUBMISSION in ctx.meta:
        return "parallel" if ctx.meta[_PARALLEL_SUBMISSION] else "serial"
    return _saved_submission_mode()


def _parallel_enabled():
    return _current_submission_mode() == "parallel"


def _run_submit(config, *, answers=None, compact=False, preview=None, parallel=None):
    from .access import require_public_form

    require_public_form(config)
    if answers is None:
        from .generator import prepare_responses

        answers = prepare_responses(config)
    runner = _runner(config, answers)
    parallel = _parallel_enabled() if parallel is None else parallel
    if parallel:
        return runner.run(compact=compact, parallel=True, preview=preview)
    return runner.run(compact=compact)


@dataclass
class SavedPreview:
    path: Path
    config: RunConfig
    answers: list
    scheduled: bool = False


@dataclass
class SavedDraft:
    path: Path
    progress: str


def _saved_batches():
    from .artifacts import is_temporary_plan
    from .previews import _remembered, candidates
    from .scheduled import active_identities

    try:
        scheduled = active_identities()
    except (OSError, ValueError) as exc:
        _info(f"Could not check active schedules: {exc}")
        scheduled = set()
    matches, unreadable = [], 0
    plan_ids = set()
    remembered = set(_remembered())
    for path, known in candidates(remembered=remembered).items():
        try:
            snapshot = path.read_bytes()
            payload = json.loads(snapshot.decode("utf-8-sig"))
        except (OSError, ValueError, RecursionError):
            unreadable += known
            continue
        if not isinstance(payload, dict) or payload.get("kind") != "gformbot-run":
            continue
        if path not in remembered and not is_temporary_plan(path, payload):
            continue
        try:
            saved, answers, identity = _validate_plan_snapshot(snapshot, payload)
            plan_ids.add(identity)
            if len(saved._submitted_indices) == saved.count:
                continue
            created = datetime.fromisoformat(payload["created_at"]).timestamp()
            matches.append((created, SavedPreview(path, saved, answers, identity in scheduled)))
        except (ValueError, OSError, KeyError, TypeError, AttributeError, OverflowError):
            unreadable += 1
    from .ai_draft import Draft, saved_paths

    for path in saved_paths():
        try:
            draft = Draft.read(path)
            if draft.owns_path and draft.identity not in plan_ids:
                matches.append((draft.created_at.timestamp(), SavedDraft(draft.path, draft.progress_label())))
        except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
            unreadable += 1
    matches.sort(key=lambda item: (item[0], str(item[1].path)), reverse=True)
    return matches, unreadable


def _batch_label(batch, created):
    if isinstance(batch, SavedDraft):
        progress = batch.progress
    else:
        saved = batch.config
        progress = f"{len(saved._submitted_indices)}/{saved.count} submitted"
        if batch.scheduled:
            progress += " · Scheduled"
    return f"{progress} | {datetime.fromtimestamp(created):%a, %d %b %Y %H:%M}"


def _select_saved_preview():
    while True:
        matches, unreadable = _saved_batches()
        if matches:
            _info("Newest first. Confirmed submissions are skipped.")
        else:
            _info("No unfinished response batches.")
        if unreadable:
            _info(f"Skipped {unreadable} unreadable saved file(s).")
        choices = [_choice(batch, _batch_label(batch, created)) for created, batch in matches]
        choices += [
            _choice("clear", "Clear saved batches"),
            _choice("refresh", "Refresh batches"),
            _choice("back", "Back"),
        ]
        selected = _ask_select(_CONTINUE_BATCHES, choices, default=None if matches else "back")
        if selected == "refresh":
            continue
        if selected == "clear":
            if _ask_confirm("Permanently delete the listed batch files, temporary files, and AI drafts?"):
                displayed = {
                    batch.path: batch.config._plan_digest
                    for _, batch in matches
                    if isinstance(batch, SavedPreview)
                }
                try:
                    _clear_saved_batches(displayed=displayed)
                except (OSError, ValueError) as exc:
                    _info(f"Could not finish clearing saved batches: {exc}")
            continue
        if selected == "back":
            return None
        if isinstance(selected, SavedDraft):
            return selected
        # Recheck progress if another process changed the selected file.
        try:
            saved, answers = _load_plan(selected.path)
            if len(saved._submitted_indices) == saved.count:
                raise ValueError("This batch has already finished.")
            return SavedPreview(selected.path, saved, answers)
        except ValueError as exc:
            _info(str(exc))


def _clear_saved_batches(*, displayed=None):
    from .local_cleanup import clear_batches

    removed, skipped, forgotten = clear_batches(displayed=displayed)
    if removed:
        files = "file" if removed == 1 else "files"
        _info(f"Deleted {removed} saved {files}.")
    if forgotten:
        plans = "plan" if forgotten == 1 else "plans"
        files = "File" if forgotten == 1 else "Files"
        _info(f"Removed {forgotten} saved {plans} from this list. {files} kept on disk.")
    if skipped:
        _info(f"Kept {skipped} file(s) that were unreadable, changed, or in use.")
    if not (removed or skipped or forgotten):
        _info("Nothing to clear.")
    return skipped


def _prepare_ai_answers(config, reference, instructions, *, save_csv=False, review_progress=None):
    options = {"review_progress": review_progress} if review_progress is not None else {}
    answers = _generate(config, reference, instructions, **options)
    if save_csv:
        from .generator import write_csv

        output = _available_path("gformbot-generated.csv")
        files = []
        write_csv(config, answers, output, created_files=files)
        config._generated_artifacts = (output.parent.resolve(), files)
        _info(f"CSV saved: {output.resolve()}")
    return answers


def _prepare_source(config, source):
    from .access import require_public_form

    require_public_form(config)
    config._quality_warnings = []
    config.__dict__.pop("_generated_artifacts", None)
    if source in {"fresh", "reference"}:
        steps = [lambda _: _reference_prompt(config, required=True)] if source == "reference" else []
        *reference, instructions = prompt_steps(
            *steps, lambda _: _ask_text("Extra instructions (optional, e.g. what to match in your CSV)")
        )
        return _prepare_ai_answers(config, reference[0] if reference else None, instructions, save_csv=True)
    if source == "own":
        if _ask_confirm("Copy a prompt to create your answer CSV?"):
            from .csv_prompt import csv_prompt

            prompt = csv_prompt(config)
            if _copy_to_clipboard(prompt):
                _info(
                    "Prompt copied. You can change the response count in its first line. "
                    "Paste it into your AI tool, then choose the CSV it creates."
                )
            else:
                _info("Clipboard unavailable. Copy this prompt, then choose the CSV it creates.")
                console.print(Text(prompt), soft_wrap=True)
        _stop_media_discovery(config)
        return _own_csv_answers(config)
    return _random_answers(config)


def _own_csv_answers(config):
    from .generator import prepare_responses

    def read(_):
        path = _select_csv()
        profiles = _import_profiles(config, path)
        config.pool_file = str(path)
        return profiles

    def sampling(_):
        return _ask_select(
            "How should rows be chosen from your CSV?",
            [
                _choice("ordered", "Use rows in order"),
                _choice("shuffle", "Shuffle rows (use each row once)"),
                _choice("sample", "Pick rows randomly (rows can repeat)"),
            ],
            default="ordered",
        )

    def count(selected):
        profiles, mode = selected
        limit = config.max_runs if mode == "sample" else min(config.max_runs, len(profiles))
        if getattr(config, "_prompt_csv_count", False) or config.count > limit:
            return _ask_number("Number of responses", min(config.count, limit), max_val=limit)
        return config.count

    profiles, mode, config.count = prompt_steps(read, sampling, count)
    return prepare_responses(config, profiles, sampling=mode)


def _random_answers(config):
    import random

    from .generator import CHOICE_TYPES, TEXT_TYPES, apply_reference_weights, make_answer, validate_answer
    from .routing import NoTerminatingRoute, Routing

    routes = Routing(config)
    fixed = {q.index: q.fixed_value for q in config.questions if q.fixed_value is not None}
    other = [
        q for q in config.questions if q.qtype in TEXT_TYPES and q.index not in fixed and not q.text_pool
    ]
    required = frozenset(q.index for q in other if q.required)

    def other_answers():
        _info(
            "Random selection supports multiple choice, checkboxes, dropdowns and numeric scales. This form also has text or date questions."
        )
        if _ask_confirm("Auto-generate answers for the other questions?"):
            return True
        if required:
            try:
                routes.choose_route(fixed, avoid_questions=required)
            except NoTerminatingRoute:
                routes.choose_route(fixed)
                _info(
                    "Every available route has a required written, date, or time answer. Use AI or your own CSV."
                )
                return None
        return False

    def compatible_reference(_):
        reference = _reference_prompt(config)
        if not reference or use_ai or not required:
            return reference
        eligible = [row for row in reference if routes.active(row).isdisjoint(required)]
        if not eligible:
            _info(
                "No guide rows follow a route that works with random choices alone. Using the form's choices."
            )
        elif len(eligible) != len(reference):
            _info("Using only guide rows that follow a route that works with random choices alone.")
        return eligible

    def distribution(selected):
        mode = _ask_select(
            "How often should each choice be picked?",
            [
                _choice("auto", "Automatic (follow your CSV, or use equal chances)"),
                _choice("manual", "Set the chances myself"),
            ],
            default="auto",
        )
        if selected[0]:
            apply_reference_weights(config, selected[0])
        return mode

    def weights(selected):
        if selected[-1] == "manual":
            _configure_weights(config)

    while True:
        use_ai = other_answers() if other else False
        if use_ai is None:
            return None
        steps = (
            [lambda _: _ask_text("Additional instructions for written answers (optional)")] if use_ai else []
        )
        try:
            reference, *extra, mode, _ = prompt_steps(compatible_reference, *steps, distribution, weights)
        except PromptBack:
            if other:
                continue
            raise
        break
    instructions = extra[0] if extra else ""
    _stop_media_discovery(config)
    validate_config(config)

    guide = []
    if reference and mode == "auto":
        for row in reference:
            active = routes.active(row)
            guide.append(
                {
                    q.index: q.fixed_value if q.fixed_value is not None else row[q.index]
                    for q in config.questions
                    if q.index in active and (q.qtype in CHOICE_TYPES or q.fixed_value is not None)
                }
            )
    if guide:
        rows = random.choices(guide, k=config.count)
        if not use_ai:
            pools = {q.index: q.text_pool for q in config.questions if q.text_pool}
            return [
                validate_answer(
                    config,
                    {
                        **{index: random.choice(pools[index]) for index in pools.keys() & routes.active(row)},
                        **row,
                    }
                    if pools
                    else row,
                    routing=routes,
                )
                for row in rows
            ]
    else:
        try:
            rows = [
                make_answer(
                    config,
                    routing=routes,
                    partial=use_ai,
                    avoid_questions=required if not use_ai else frozenset(),
                )
                for _ in range(config.count)
            ]
        except NoTerminatingRoute as exc:
            if use_ai or not required:
                raise
            raise ValueError(
                "These choice weights leave no route that can be completed with random choices alone. "
                "Adjust the weights or allow AI to answer the other questions."
            ) from exc
    if use_ai:
        return _generate(config, reference, instructions, partials=rows)
    return rows


def _first_use(marker_name):
    from .previews import index_path

    marker = index_path().with_name(marker_name)
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch(exist_ok=False)
    except OSError:
        return False
    return True


def _offer_star(config, total, finished):
    if (
        _INQUIRER
        and finished is True
        and total == getattr(config, "_requested_count", total)
        and _first_use("star-prompt-seen")
    ):
        ctx = click.get_current_context(silent=True)
        if wizard_navigation.get() and ctx is not None:
            ctx.meta[_STAR_PROMPT] = True
        else:
            _print_star_prompt()


def _wizard():
    if _INQUIRER and _first_use("welcome-seen"):
        _print_welcome()
    else:
        _print_banner()
    _info("Arrow keys to choose, Enter to select, Backspace twice to go back.")
    ctx = click.get_current_context(silent=True)
    while True:
        choices = [
            _choice("quick", "Quick submit"),
            _choice("new", "Start a new form"),
            _choice("saved", _CONTINUE_BATCHES),
        ]
        try:
            options = {"star_prompt": True} if ctx and ctx.meta.pop(_STAR_PROMPT, False) else {}
            task = _ask_select(
                "Start",
                choices + [_choice("more", "More options"), _choice("exit", "Exit")],
                default="new",
                **options,
            )
            if task == "exit":
                return
            if task == "quick":
                _quick_submit()
            elif task == "new":
                _new_batch_wizard()
            elif task == "saved":
                _resume_batch()
            elif task == "more":
                _more_options()
        except (GenerationDeferred, PromptBack):
            continue
        finally:
            discard_pending_input()


def _show_scheduled_batch(job, config):
    from .schedule_window import Window, format_time, format_window
    from .scheduled import cancel

    _info(f"Scheduled for {format_window(Window(job.start_at, job.end_at))}.")
    _info(f"{len(config._submitted_indices)}/{job.total} submissions confirmed.")
    _info(f"Next attempt around {format_time(job.next_at)}.")
    if job.detail:
        _info(job.detail)
    action = _ask_select(
        "Scheduled batch",
        [_choice("back", "Back"), _choice("cancel", "Cancel scheduled submissions")],
        default="back",
    )
    if action == "cancel" and _ask_confirm("Cancel the remaining scheduled submissions?"):
        if cancel(job):
            _info("Schedule cancelled. An in-flight submission may still finish. Saved answers are kept.")
        else:
            _info("That schedule is no longer active.")


def _resume_batch():
    from .scheduled import find

    while selected := _select_saved_preview():
        try:
            if isinstance(selected, SavedDraft):
                path = _resume_generation(None, selected.path)
                config, answers = _load_plan(path)
                selected = SavedPreview(path, config, answers)
            else:
                _info(f"Form: {selected.config.form_title or 'Untitled form'}")
            identity = getattr(selected.config, "_batch_identity", None)
            job = find(identity) if identity is not None else None
            if job is not None:
                if job.active:
                    _show_scheduled_batch(job, selected.config)
                    continue
                if job.detail:
                    _info(job.detail)
            try:
                local = _matching_local_config(selected.config)
            except (OSError, ValueError):
                local = None
            if local is not None:
                selected.config.log_file = local.log_file
            _manage_batch(selected.config, selected.answers, selected.path)
        except PromptBack:
            continue
        except (OSError, ValueError) as exc:
            _info(f"Could not continue this batch: {exc}")
            continue
        return


def _quick_reference():
    while _ask_confirm("Use a CSV as a guide? (optional)", completed=True):
        try:
            return _select_csv("Choose reference CSV")
        except (PromptBack, FileSelectionCancelled):
            pass
        except (OSError, ValueError) as exc:
            _info(f"Could not open the CSV picker: {exc}")
    return None


def _quick_submit():
    _section("Quick submit")
    mode = _current_submission_mode()
    if mode == "scheduled":
        _info("The batch will be sent automatically during the time window you choose.")
    else:
        _info("The full batch is submitted automatically when it is ready.")
    _info("For media questions, add observations to Extra instructions as Q12: detail; Q13: detail.")
    steps = [
        lambda _: _url_prompt(completed=True),
        lambda _: _ask_number("Number of responses", completed=True),
        lambda _: _ask_text("Extra instructions (optional)", completed=True),
        lambda _: _quick_reference(),
    ]
    if mode == "scheduled":
        steps.append(lambda selected: _ask_schedule_window(selected[1]))
    url, count, message, like, *windows = prompt_steps(*steps)
    with ExitStack() as connections:
        preview = None
        parallel = count > 1 and mode == "parallel"

        def warmup():
            nonlocal preview
            if preview is None:
                preview = _start_submission_warmup(config, count, connections, quick=True)

        def review_progress(checked, total):
            if checked < total and checked * 10 >= total * 9:
                warmup()

        try:
            with console.status("Reading form..."):
                config = _run_inspect(url, display=False)
            _info(f"Form: {config.form_title or 'Untitled form'}")
            config.count = count
            reference = _import_profiles(config, like, preview=False) if like else None
            options = {"review_progress": review_progress} if parallel else {}
            answers = _prepare_ai_answers(config, reference, message, **options)
            if getattr(config, "_quality_warnings", None):
                connections.close()
                preview = None
                options = {}
            else:
                options = {"warmup": warmup} if parallel and preview is None else {}
            path = _save_plan(config, answers, source="reference" if like else "fresh", **options)
        except FileSelectionCancelled:
            _info("No guide imported. Start Quick submit again to choose a different CSV or skip it.")
        except (OSError, ValueError) as exc:
            console.print(Text(f"Quick submit could not finish: {exc}", style="yellow"))
        else:
            options = {"preview": preview} if preview is not None else {}
            if windows:
                options = {"mode": "scheduled", "window": windows[0]}
            _submit_wizard_plan(config, answers, path, automatic=True, **options)


def _choose_submission_mode(current):
    choice = _ask_select(
        "Submission mode",
        [_choice(mode, label) for mode, label in _SUBMISSION_MODES.items()] + [_choice("back", "Back")],
        default=current,
    )
    return None if choice == "back" else choice


def _submission_mode():
    try:
        choice = _choose_submission_mode(_current_submission_mode())
    except PromptBack:
        return
    if choice is not None:
        from .locking import file_lock
        from .state import atomic_json

        path = _submission_mode_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with file_lock(path, timeout=5):
                atomic_json(path, {"mode": choice}, compact=True)
        except OSError as exc:
            raise ValueError(f"Could not save submission mode: {exc.strerror or exc}") from None
        notices = {
            "parallel": "Parallel submission selected.",
            "serial": "One-at-a-time submission selected.",
            "scheduled": "Scheduled submission selected. Choose a time window for each batch.",
        }
        _info(notices[choice])


def _more_options():
    choices = [
        _choice("doctor", "Check setup"),
        _choice("activity", "View recent activity"),
        _choice("feedback", "Send feedback"),
        _choice("back", "Back"),
    ]
    star_prompt = False
    while True:
        task = _ask_select("More options", choices, star_prompt=star_prompt)
        star_prompt = False
        if task == "back":
            return
        if task == "doctor":
            _check_setup()
        elif task == "activity":
            try:
                _activity_summary(_read_activity(DEFAULT_LOG_NAME, 20))
            except (OSError, ValueError) as exc:
                _info(f"Could not read recent activity: {exc}")
        elif task == "feedback":
            star_prompt = _send_feedback()


def _show_feedback_wait(seconds):
    if not seconds:
        _info("Feedback is temporarily limited. Try again later.")
        return
    minutes, seconds = divmod(seconds, 60)
    remaining = [f"{minutes} min"] if minutes else []
    if seconds:
        remaining.append(f"{seconds} sec")
    _info(f"You can send feedback again in {' '.join(remaining)}.")


def _send_feedback():
    from uuid import uuid4

    from .feedback import check_feedback, post_feedback, validate_message

    try:
        with console.status("Checking server connection...", spinner="dots", spinner_style="green"):
            status, seconds = check_feedback()
        if status == 429:
            _show_feedback_wait(seconds)
            return False
        if status != 204:
            _info("Could not check feedback availability. Try again later.")
            return False

        while message := _ask_text("Feedback (Enter to cancel)\n"):
            try:
                validate_message(message)
                _, key = _api_settings()
                if key is not None:
                    key.guard(message)
            except ValueError as exc:
                _info(str(exc))
                continue
            break
        if not message or not _ask_confirm("Send this feedback?"):
            return False

        request_id = str(uuid4())
        while True:
            with console.status("Sending feedback..."):
                status, seconds = post_feedback(request_id, message)
            if status == 204:
                _info("Feedback sent. Thanks!")
                return True
            if status == 429:
                _show_feedback_wait(seconds)
            elif status == 0 or 500 <= status < 600:
                if _ask_confirm("Could not confirm delivery. Retry?"):
                    continue
            else:
                _info("The receiver could not accept your feedback.")
            return False
    except (PromptBack, EOFError, KeyboardInterrupt):
        return False


def _new_batch_wizard():
    while True:
        url = _url_prompt()
        try:
            config = _run_inspect(url)
        except ValueError as exc:
            console.print(Text(str(exc), style="yellow"))
            continue
        config._prompt_csv_count = True
        try:
            _form_choices(config)
        except PromptBack:
            continue
        finally:
            _stop_media_discovery(config)
        return


def _ai_source():
    return _ask_select(
        "How should AI create the answers?",
        [
            _choice("fresh", "Create new fictional responses"),
            _choice("reference", "Use an existing CSV as a guide"),
        ],
        default="fresh",
    )


def _form_choices(config):
    while True:
        choices = [
            _choice("generate", "Generate answers with AI"),
            _choice("own", "Use my own answers"),
            _choice("random", "Pick answers randomly (best for choice questions)"),
            _choice("inspect", "View this form's questions"),
        ]
        options = {}
        if config.media:
            choices.append(_choice("media", _MEDIA_LINKS))
            options["media"] = config
        source = _ask_select("Where should the answers come from?", choices, default="generate", **options)
        if source == "media":
            _show_media_links(config)
            continue
        if source == "inspect":
            _show_form(config)
            continue

        def set_count(_):
            config.count = _ask_number("Number of new responses", max_val=config.max_runs)

        def prepare(selected, source=source):
            picked = selected[0] if source == "generate" else source
            return picked, _prepare_source(config, picked)

        try:
            if source == "own":
                picked, answers = prepare([])
            else:
                steps = [lambda _: _ai_source()] if source == "generate" else []
                *_, (picked, answers) = prompt_steps(*steps, set_count, prepare)
        except PromptBack:
            continue
        except FileSelectionCancelled:
            _info("No file chosen. Choose another way to get answers.")
            continue
        except (OSError, ValueError) as exc:
            _info(f"Could not prepare responses: {exc}")
            _info("Choose another way to get answers and try again.")
            continue
        if answers is None:
            continue
        config.log_file = DEFAULT_LOG_NAME
        target = _save_plan(config, answers, source=picked)
        try:
            _manage_batch(config, answers, target)
        except PromptBack:
            _info(f"Answers kept: {clean_path(target).resolve()}")
            continue
        return


class _HelpGroup(click.Group):
    def format_help(self, ctx, formatter):
        title = "Hey, need a hand?"
        if not os.environ.get("NO_COLOR"):
            title = click.style(title, fg="bright_cyan", bold=True)
        formatter.write(title + "\n")
        self.format_help_text(ctx, formatter)
        self.format_epilog(ctx, formatter)
        formatter.write_paragraph()
        self.format_usage(ctx, formatter)
        self.format_options(ctx, formatter)


@click.group(
    cls=_HelpGroup,
    invoke_without_command=True,
    context_settings={"help_option_names": ["-h", "--help"]},
    epilog=(
        "Want to skip the menu? Send AI-generated answers or use your own CSV with one command.\n\n"
        "\b\n"
        '  gformbot generate "FORM_URL" -n 3\n'
        '  gformbot generate "FORM_URL" --data answers.csv\n'
        "\n"
        "Replace FORM_URL with your link. Add --help after any command for more help."
    ),
)
@click.version_option(__version__, prog_name="gformbot")
@click.pass_context
def cli(ctx):
    """Type gformbot and I'll help you make sample responses.
    Have a public Google Form link ready for a form you're allowed to submit to.

    Want to see the questions and review first? Pick Start a new form.

    In a hurry? Pick Quick submit. I'll write and send the answers.

    Interrupted? Continue batches picks up your saved work.

    To see your current settings, choose Check setup under More options.
    """
    if ctx.invoked_subcommand is None:
        from .usage_reporting import schedule

        if _INQUIRER:
            from .updates import start_check

            ctx.meta[_UPDATE_CHECK] = start_check()
        schedule()
        _start_scheduled_worker()
        token = wizard_navigation.set(True)
        try:
            _wizard()
        finally:
            wizard_navigation.reset(token)


def _response_options(function):
    """Keep the fast and prepare-only commands on the same input contract."""
    options = [
        click.option(
            "--date-order",
            type=click.Choice(["mdy", "dmy"]),
            help="Tell me how to read your CSV dates: month first (mdy) or day first (dmy).",
        ),
        click.option(
            "-n",
            "--count",
            type=click.IntRange(1, 500),
            help="How many responses? Skip this to use the saved count or start with 1.",
        ),
        click.option(
            "-m", "--message", default="", help="Tell the AI what your answers should sound like or include."
        ),
        click.option(
            "--like",
            type=click.Path(exists=True, dir_okay=False),
            help="Give the AI a CSV to use as an example.",
        ),
        click.option(
            "--data",
            type=click.Path(exists=True, dir_okay=False),
            help="Bring your own answers in a CSV or a saved JSON plan.",
        ),
        click.option(
            "--quality",
            type=click.Path(exists=True, dir_okay=False),
            help="Use a JSON file to set your rules for answers and review.",
        ),
    ]
    for option in reversed(options):
        function = option(function)
    return function


def _media_instructions(message):
    facts = list(re.finditer(r"(?:^|[;\n])\s*[Qq]([1-9][0-9]{0,8}):\s*", message))
    if not facts:
        return message, {}
    evidence = {}
    for index, field in enumerate(facts):
        key = field[1]
        end = facts[index + 1].start() if index + 1 < len(facts) else len(message)
        value = message[field.end() : end].strip()
        if not value or key in evidence:
            raise ValueError(f"Give one nonempty observation for Q{key}.")
        evidence[key] = value
    return message[: facts[0].start()].strip(), evidence


def _command_answers(
    url,
    count,
    message,
    like,
    data,
    date_order=None,
    *,
    cleanup_on_success=True,
    quality=None,
):
    """Reuse the wizard's preparation path without its tables and questions."""
    from .generator import load_reference, prepare_responses
    from .inspector import schema_fingerprint

    if data and (like or message.strip() or quality):
        raise ValueError("--data uses your exact answers; do not combine it with AI generation options.")
    if like and clean_path(like).suffix.lower() != ".csv":
        raise ValueError("--like needs a CSV file.")
    if data and clean_path(data).suffix.lower() not in {".csv", ".json"}:
        raise ValueError("--data needs a CSV file or saved response JSON.")
    current = _run_inspect(url, display=False)
    config = _matching_local_config(current) or current
    config.instructions = current.instructions
    config.requires_signin = current.requires_signin
    config.one_response = current.one_response
    config.email_collection = current.email_collection
    if date_order is not None:
        config.csv_date_order = date_order
    if data and clean_path(data).suffix.lower() == ".json":
        log_file = config.log_file
        config, answers = _load_plan(data)
        config.log_file = log_file
        if schema_fingerprint(config) != schema_fingerprint(current):
            raise ValueError("The saved responses belong to a different or changed form.")
        if config._instructions_known and config.instructions != current.instructions:
            raise ValueError("The form instructions have changed. Prepare new responses for this form.")
        remaining = len(answers) - len(config._submitted_indices)
        if not remaining:
            raise ValueError("All responses in this file were already submitted.")
        if count is not None and count != remaining:
            raise ValueError(
                f"This file has {remaining} remaining responses; -n cannot change its exact answers."
            )
        config.requires_signin = current.requires_signin
        config.one_response = current.one_response
        config.email_collection = current.email_collection
        save_config(config, DEFAULT_CONFIG_NAME)
        return config, answers, clean_path(data), False
    if count is not None:
        config.count = count
    source = data or like
    if source and (
        not config.pool_file or clean_path(config.pool_file).resolve() != clean_path(source).resolve()
    ):
        config.pool_column_map = {}
        for question in config.questions:
            question.pool_column = None
    config.pool_file = str(clean_path(data).resolve()) if data else None
    validate_config(config)
    if data:
        answers = prepare_responses(config, load_reference(config, data), ordered=True)
    else:
        reference = load_reference(config, like) if like else None
        policy = _quality_policy(quality)
        answers = _generate(
            config,
            reference,
            message,
            policy=policy,
        )
    path = _save_plan(
        config,
        answers,
        source="generate" if cleanup_on_success else "prepare",
        cleanup_on_success=cleanup_on_success,
    )
    save_config(config, DEFAULT_CONFIG_NAME)
    return config, answers, path, True


@cli.command()
@click.argument("url")
@_response_options
@click.option(
    "--parallel/--serial",
    default=None,
    help="Send several at a time or go one by one. Applies to this run.",
)
@click.option("--log-answers", is_flag=True, help="Keep this run's full answers in your local activity log.")
def generate(
    url, count, message, like, data, date_order=None, quality=None, parallel=None, log_answers=False
):
    """Make and send a batch.

    Ready to submit? Give me your public form link and use -n to say how many
    responses you want. Already have the answers? Use --data with your CSV or
    saved JSON plan. I'll send them straight to your form.
    """
    from .usage_reporting import schedule

    if parallel is None and _saved_submission_mode() == "scheduled":
        raise click.UsageError(
            "Scheduled mode needs a time window. Run gformbot to schedule a batch, "
            "or add --parallel or --serial to submit immediately."
        )
    schedule()
    ctx = click.get_current_context()
    ctx.meta[_PARALLEL_SUBMISSION] = _saved_parallel_mode() if parallel is None else parallel
    ctx.meta[_LOG_ANSWERS] = log_answers
    config, answers, path, owned = _command_answers(
        url,
        count,
        message,
        like,
        data,
        date_order,
        quality=quality,
    )
    with _locked_submission(config, answers, path, interactive=False) as remaining:
        if not owned:
            _remember_plan(path)
        finished = _run_submit(config, answers=remaining, compact=True)
        _finish_plan(path, config._plan_digest, keep_files=not owned or finished is False)
    if remaining:
        _offer_star(config, len(answers), finished)
    if _parallel_enabled() and finished is False:
        raise click.ClickException(f"Some responses need attention. Open {_CONTINUE_BATCHES} from Start.")


@cli.command()
@click.argument("url", required=False)
@_response_options
@click.option("--resume", type=click.Path(exists=True, dir_okay=False), help="Pick up from a saved AI draft.")
def prepare(url, count, message, like, data, date_order=None, resume=None, quality=None):
    """Save a batch for later.

    Want to make the batch now and send it another time? I'll save it as a JSON plan.
    When you're ready to send it, here's what to run.

    \b
    gformbot generate "FORM_URL" --data "PLAN.json"
    """
    from .usage_reporting import schedule

    schedule()
    if resume is not None:
        if count is not None or message or like or data or date_order:
            raise ValueError(
                "--resume uses the saved generation settings. --quality may only add evidence or placeholders."
            )
        path = _resume_generation(url, resume, evidence=_quality_policy(quality))
    else:
        if url is None:
            raise click.UsageError("Provide a form URL or use --resume with a draft file.")
        _, _, path, _ = _command_answers(
            url,
            count,
            message,
            like,
            data,
            date_order,
            cleanup_on_success=False,
            quality=quality,
        )
    _info(f'Ready. Open with: gformbot preview "{path.resolve()}"')


def _quality_policy(path):
    if path is None:
        return None
    value = json.loads(clean_path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("The quality policy must be a JSON object.")
    return value


def _resume_generation(url, resume, *, evidence=None):
    from .ai_draft import Draft
    from .locking import file_lock

    path = clean_path(resume).absolute()
    with file_lock(Draft.resume_lock_path(path)):
        draft = Draft.read(path)
        if url is None:
            _info(f"Form: {draft.config.form_title or 'Untitled form'}")
            url = draft.config.url
        draft.check_form(_run_inspect(url, display=False))
        answers = _generate(
            draft.config,
            draft.reference,
            draft.instructions,
            partials=draft.partials,
            draft=draft,
            evidence=evidence,
        )
        return _save_plan(draft.config, answers, source="prepare", cleanup_on_success=False)


@cli.command()
@click.argument("file", required=False, type=click.Path(exists=True, dir_okay=False))
def preview(file):
    """Open a saved plan.

    Give me the JSON file or pick an unfinished plan from the list. I'll open it
    in your usual app for JSON files.
    """
    from .previews import available

    if file:
        path = clean_path(file).resolve()
        if path.suffix.lower() != ".json":
            raise ValueError("Choose a saved JSON file.")
        _load_plan(path)
    else:
        records = []
        for candidate in available():
            try:
                payload = json.loads(candidate.read_text(encoding="utf-8-sig"))
                if payload.get("kind") == "gformbot-run":
                    config, answers = _load_plan(candidate)
                    count = len(answers) - len(config._submitted_indices)
                    label = f"{config.form_title} | {count} not submitted"
                else:
                    continue
                if count:
                    records.append(
                        (candidate.stat().st_mtime, _choice(candidate, f"{label} | {candidate.name}"))
                    )
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                continue
        if not records:
            _info("No unfinished saved responses found.")
            return
        path = _ask_select(
            "Open saved responses (newest first)",
            [choice for _, choice in sorted(records, key=lambda item: item[0], reverse=True)]
            + [_choice("back", "Back")],
        )
        if path == "back":
            return
    if click.launch(str(path)) != 0:
        raise ValueError(f"Could not open {path}. Set a default application for JSON files.")


def _api_settings():
    ctx = click.get_current_context(silent=True)
    return ctx.meta.get(_API_SETTINGS, (None, None)) if ctx is not None else (None, None)


def _read_api_key(current):
    from getpass import GetPassWarning, getpass
    from warnings import catch_warnings, simplefilter

    from .api_key import ApiKey

    if not interactive_input():
        raise ValueError("Hidden input needs an interactive terminal.")
    action = "keep the current key" if current is not None else "cancel"
    with catch_warnings():
        simplefilter("error", GetPassWarning)
        while True:
            try:
                value = getpass(f"API key (hidden, Enter to {action}): ")
            except (GetPassWarning, OSError):
                raise ValueError("Hidden input is unavailable in this terminal.") from None
            finally:
                discard_pending_input()
            try:
                return ApiKey(value) if value else current
            except ValueError as exc:
                _info(str(exc))


def _ask_api_field(message, validate, default=""):
    while True:
        value = _ask_text(message, default)
        try:
            return validate(value) or value
        except ValueError as exc:
            _info(str(exc))


def _choose_api_model(provider, models, default=""):
    from .api_options import _validate_model

    if models:
        manual, back = object(), object()
        recommended = next(iter(models))
        model = _ask_select(
            "Model",
            [_choice(model, f"{model} (recommended)" if model == recommended else model) for model in models]
            + [_choice(manual, "Enter a model ID manually"), _choice(back, "Back")],
            default=recommended,
        )
        if model is back:
            raise PromptBack
        if model is not manual:
            return model
    return _ask_api_field(
        "Model ID or deployment name", lambda value: _validate_model(provider, value), default
    )


def _choose_api_reasoning(provider, model, levels):
    from .api_catalog import reasoning_levels
    from .api_options import _reasoning_value

    _info("Checking available reasoning levels...")
    if levels is None:
        levels = reasoning_levels(provider, model)
    choice = _ask_select(
        "Reasoning level",
        [
            _choice("default", "Use model default"),
            *(_choice(level, level.capitalize()) for level in levels),
            _choice("advanced", "Enter advanced settings"),
            _choice("back", "Back"),
        ],
        default="default",
    )
    if choice == "back":
        raise PromptBack
    if choice == "default":
        return ""
    if choice != "advanced":
        return choice

    def validate(value):
        level = _reasoning_value(provider, value)
        if not isinstance(level, str):
            return value
        level = level.lower()
        if level not in {"auto", "default", "none", "minimal", "low", "medium", "high", "xhigh", "max"}:
            raise ValueError(
                "Enter a reasoning level such as low, medium, or high, a token budget, or JSON options."
            )
        return level

    return _ask_api_field("Reasoning level, token budget, or API options JSON (optional)", validate)


def _choose_api(current, key):
    from .api_catalog import CatalogError, discover_models
    from .api_options import PROVIDERS, ApiOptions, _endpoint_url

    choice = _ask_select(
        "API provider",
        [_choice(identifier, provider.label) for identifier, provider in PROVIDERS.items()]
        + [_choice("back", "Back")],
        default=current.provider if current is not None else None,
    )
    if choice == "back":
        return None
    existing = current if current is not None and current.provider == choice else None
    endpoint = ""
    if not PROVIDERS[choice].url:
        endpoint = _ask_api_field(
            "Full HTTPS API endpoint",
            lambda value: _endpoint_url(choice, value),
            existing.endpoint if existing else "",
        )
    destination = endpoint or PROVIDERS[choice].url
    if key is not None:
        key.guard(unquote(destination))
    if choice in {"custom", "custom-responses"} and not _ask_confirm(
        f"Send API requests and your key to {destination}?"
    ):
        return None
    previous = key if existing is not None and existing.endpoint == endpoint else None
    _info(
        f"Your key is used for this session and sent to {urlsplit(destination).netloc}. "
        "API usage can incur charges."
    )
    selected_key = _read_api_key(previous)
    if selected_key is None:
        return None
    selected_key.guard(unquote(destination))
    _info("Checking available models...")
    try:
        models = discover_models(choice, endpoint, selected_key)
    except CatalogError as exc:
        _info(str(exc))
        if exc.status == 401:
            return None
        models = {}
    try:
        model, reasoning = prompt_steps(
            lambda _: _choose_api_model(choice, models, existing.model if previous is not None else ""),
            lambda answers: _choose_api_reasoning(choice, answers[0], models.get(answers[0])),
        )
    except PromptBack:
        return None
    selected = ApiOptions(choice, model, reasoning=reasoning, endpoint=endpoint)
    settings = json.dumps(
        (selected.to_dict(), selected.reasoning_value, unquote(selected.url)), ensure_ascii=False
    )
    if key is not None:
        key.guard(settings)
    selected_key.guard(settings)
    return selected, selected_key


def _check_setup():
    ctx = click.get_current_context()
    while True:
        doctor.callback()
        current, key = _api_settings()
        if current is None:
            choices = [_choice("api", "Connect an AI provider")]
        else:
            choices = [_choice("api", "Change API settings"), _choice("guest", "Use built-in generation")]
        choices.insert(0, _choice("submission", "Submission mode"))
        try:
            action = _ask_select("Check setup", [*choices, _choice("back", "Back")], default="submission")
            if action == "back":
                return
            if action == "submission":
                _submission_mode()
            elif action == "guest":
                ctx.meta.pop(_API_SETTINGS, None)
            else:
                selection = _choose_api(current, key)
                if selection is not None:
                    ctx.meta[_API_SETTINGS] = selection
        except PromptBack:
            return
        except (EOFError, KeyboardInterrupt):
            _info("API setup cancelled.")
        except ValueError as exc:
            _info(str(exc))


@cli.command()
@click.option("--check", is_flag=True, help="Exit with an error if a local requirement is missing.")
def doctor(check=False):
    """Check your setup.

    Is something acting up? I'll show which AI provider and submission mode you're using,
    and whether the required libraries and output folder are ready to use.
    """
    import importlib.util

    from . import file_picker

    table = Table(title="Setup", header_style="bold cyan")
    table.add_column("Check")
    table.add_column("Result")
    table.add_row("Python", sys.version.split()[0])
    table.add_row("Execution", "Direct HTTP")
    table.add_row("Submission mode", _SUBMISSION_MODES[_current_submission_mode()])
    api, key = _api_settings()
    table.add_row("AI provider", api.spec.label if api is not None else "ChatGPT guest")
    table.add_row("API key", "Set (this session)" if key is not None else "None")
    if api is not None:
        table.add_row("AI model", Text(api.model))
        reasoning = api.reasoning_value
        label = "Advanced settings" if isinstance(reasoning, dict) else str(reasoning)
        table.add_row("Reasoning", Text(label if reasoning is not None else "Model default"))
    missing = []
    for module, label, required in (
        ("urllib3", "HTTP client", True),
        ("certifi", "TLS certificates", True),
    ):
        present = importlib.util.find_spec(module) is not None
        if required and not present:
            missing.append(f"{label} ({module})")
        table.add_row(
            label,
            "Available" if present else "Missing" if required else "Missing (optional)",
        )
    clipboard = (
        importlib.util.find_spec("pyperclip") is not None
        if sys.platform == "win32"
        else next(_clipboard_readers(), None) is not None
    )
    table.add_row("Clipboard", "Available" if clipboard else "Missing (optional)")
    table.add_row("File picker", "Available" if file_picker.available() else "Paste a path")
    writable = os.access(Path.cwd(), os.W_OK)
    table.add_row("Output folder", "Writable" if writable else "Not writable")
    console.print(table)
    if check and (missing or not writable):
        raise click.ClickException(
            "Setup incomplete: " + ", ".join(missing or ["a writable output folder"]) + "."
        )


@cli.command("config")
@click.argument("config_path", default=DEFAULT_CONFIG_NAME)
@click.option("--show", is_flag=True, help="See the current form settings. This is also the default.")
@click.option("--edit", is_flag=True, help="Open the settings file so you can edit it.")
@click.option("--reset", "reset_settings", is_flag=True, help="Clear your saved form settings.")
@click.option("--yes", is_flag=True, help="Use with --reset to skip the confirmation.")
def config_cmd(config_path, show, edit, reset_settings, yes):
    """See your form settings.

    Run this on its own to read your settings. Use --edit to change them or --reset
    to clear them.
    """
    if show and edit:
        raise click.UsageError("Choose either --show or --edit.")
    if reset_settings and (show or edit):
        raise click.UsageError("Use --reset by itself.")
    if yes and not reset_settings:
        raise click.UsageError("--yes requires --reset.")
    path = clean_path(config_path)
    if reset_settings:
        from .local_cleanup import reset_config

        if yes or click.confirm(f"Remove saved form settings at {path.absolute()}?"):
            _info("Form settings reset." if reset_config(path) else "No saved form settings to reset.")
        return
    if not path.is_file():
        raise ValueError(
            f"Config not found: {path}. Run gformbot prepare URL or create responses in the wizard first."
        )
    if edit:
        editor = os.environ.get("EDITOR")
        if editor:
            subprocess.run([*shlex.split(editor), str(path)], check=True)
        elif os.name == "nt":
            os.startfile(str(path.resolve()))
        else:
            subprocess.run([shutil.which("nano") or shutil.which("vi") or "vi", str(path)], check=True)
    else:
        from rich.syntax import Syntax

        console.print(Syntax(path.read_text(encoding="utf-8"), "yaml", word_wrap=True))


def _read_activity(log_path, last):
    from .logger import recent_results
    from .state import Journal

    path = clean_path(log_path)
    csv_present = True
    try:
        rows, skipped = recent_results(path, last)
    except FileNotFoundError:
        csv_present = False
        rows, skipped = [], 0
    except csv.Error as exc:
        raise ValueError(f"Could not parse the run log: {exc}") from exc
    if skipped:
        _info(f"Skipped {skipped} incomplete log row(s).")
    wave_rows = Journal.read_wave_activity(path, last)
    if wave_rows:
        rows = sorted([*wave_rows, *rows], key=lambda row: row["timestamp"], reverse=True)[:last]
    if not rows:
        _info("The run log is empty." if csv_present else "No run log yet.")
    return rows


def _result_status(row):
    if row["status"] == "OK":
        return "Success", "green"
    if row["status"] == "UNCERTAIN":
        return "Needs checking", "yellow"
    if row["status"] == "ERROR":
        return "Needs checking" if "uncertain" in row["message"].lower() else "Failed", "yellow"
    return row["status"], ""


def _activity_summary(rows):
    from .logger import result_label, result_time

    if not rows:
        return
    if console.width < 65:
        _section("Recent activity")
        for row in rows:
            status, style = _result_status(row)
            console.print(Text(f"{status} · Response {row['run']}", style=style))
            console.print(Text(f"{result_time(row)} · {result_label(row)}"))
        return
    table = Table(title="Recent activity", header_style="bold cyan")
    table.add_column("Time (local)", no_wrap=True)
    table.add_column("Form", ratio=1)
    table.add_column("Response", justify="right")
    table.add_column("Result")
    for row in rows:
        status, style = _result_status(row)
        table.add_row(
            Text(result_time(row)), Text(result_label(row)), Text(row["run"]), Text(status, style=style)
        )
    console.print(table)


def _activity_details(row):
    from .logger import result_label, result_time

    status, style = _result_status(row)
    _section(f"{result_label(row)} · Response {row['run']}")
    console.print(Text(f"{result_time(row)} · {status}", style=style))
    for label, key in (("Result", "message"), ("Batch", "batch_id"), ("Form link", "form_url")):
        if row.get(key):
            console.print(Text(f"{label}: {row[key]}"))
    if not row.get("answers"):
        _info("Answers were not saved for this response.")
        return
    try:
        answers = json.loads(row["answers"])
    except (ValueError, RecursionError):
        answers = row["answers"]
    if isinstance(answers, dict):
        table = Table.grid(padding=(0, 1))
        table.add_column(style="cyan", no_wrap=True)
        table.add_column()
        for key, answer in answers.items():
            value = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
            table.add_row(Text(f"Q{key}"), Text(value or "(blank)"))
        console.print(table)
    else:
        console.print(Text(row["answers"]))


def _activity_followups(log_path, last):
    from .followups import display
    from .state import Journal

    display(Journal("").followups(log_path=log_path, last=last), _run_ui(), full=True)


@cli.command()
@click.argument("log_path", default=DEFAULT_LOG_NAME)
@click.option(
    "-n",
    "--last",
    default=20,
    type=click.IntRange(1, 500),
    help="How many recent results? I show 20 by default.",
)
@click.option("--followups", is_flag=True, help="See the form's instructions or links from after submission.")
@click.option("--details", is_flag=True, help="See what happened and read any answers you chose to log.")
@click.option("--clear", is_flag=True, help="Clear the activity in this log.")
@click.option("--yes", is_flag=True, help="Use with --clear to skip the confirmation.")
def log(log_path, last, followups, details, clear, yes):
    """See your recent runs.

    Looking for a past run? I'll show the newest activity first. Use --details
    to see what happened in each run.
    """
    if followups and details:
        raise click.UsageError("Choose either --followups or --details.")
    if yes and not clear:
        raise click.UsageError("--yes requires --clear.")
    if clear:
        from click.core import ParameterSource

        from .logger import clear_activity

        if (
            followups
            or details
            or click.get_current_context().get_parameter_source("last") is not ParameterSource.DEFAULT
        ):
            raise click.UsageError("Use --clear without display options.")
        if yes or click.confirm(f"Clear activity for {clean_path(log_path).absolute()}?"):
            cleared = clear_activity(log_path)
            _info("Activity cleared." if cleared else "No activity to clear.")
        return
    if followups:
        _activity_followups(log_path, last)
        return
    rows = _read_activity(log_path, last)
    if details:
        for row in rows:
            _activity_details(row)
    else:
        _activity_summary(rows)


@cli.command()
@click.option("--yes", is_flag=True, help="Reset your local data without asking you to confirm.")
def reset(yes):
    """Start fresh.

    I'll ask before clearing your local activity, managed saved batches and preferences.
    Submission recovery records stay so GFormBot can recognize answers it already sent.
    """
    from .local_cleanup import reset_config, reset_preferences
    from .logger import clear_all_activity

    if not yes and not click.confirm(
        "Clear local activity, managed saved batches, and preferences? Submission recovery records are kept."
    ):
        return
    path = Path(DEFAULT_CONFIG_NAME)
    log_paths = [DEFAULT_LOG_NAME]
    try:
        if path.is_file() and (configured_log := load_config(path).log_file):
            log_paths.append(configured_log)
    except (OSError, ValueError):
        pass
    incomplete = False
    try:
        _, kept_logs = clear_all_activity(*log_paths)
    except (OSError, ValueError) as exc:
        incomplete = True
        _info(f"Could not clear activity: {exc}")
    else:
        incomplete = bool(kept_logs)
        for log_path in kept_logs:
            _info(f"Could not clear activity file: {log_path}")
    try:
        incomplete |= bool(_clear_saved_batches())
    except (OSError, ValueError) as exc:
        incomplete = True
        _info(f"Could not clear saved batches: {exc}")
    try:
        reset_config(path)
    except (OSError, ValueError) as exc:
        incomplete = True
        _info(f"Could not reset form settings: {exc}")
    _, kept_preferences = reset_preferences()
    for preference in kept_preferences:
        _info(f"Could not reset preference: {preference}")
    if incomplete or kept_preferences:
        raise click.ClickException("Reset was incomplete. Submission recovery records kept.")
    _info("Local data cleared and default settings restored. Submission recovery records kept.")


def main():
    try:
        cli(standalone_mode=False)
    except (KeyboardInterrupt, click.Abort):
        click.echo("Cancelled.", err=True)
        raise SystemExit(130) from None
    except click.ClickException as exc:
        exc.show()
        raise SystemExit(exc.exit_code) from None
    except Exception as exc:
        if os.environ.get("GFORMBOT_DEBUG") == "1":
            raise
        click.echo(f"Error: {exc}", err=True)
        raise SystemExit(1) from None
