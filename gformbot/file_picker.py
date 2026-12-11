"""Open the platform's file chooser and return the selected CSV path."""

import os
import subprocess
import sys
from collections import deque
from contextlib import suppress
from importlib.util import find_spec
from pathlib import Path
from urllib.parse import unquote_to_bytes, urlsplit
from uuid import uuid4

_WINDOWS_SCRIPT = """
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName PresentationFramework
$dialog = New-Object Microsoft.Win32.OpenFileDialog
$dialog.Title = $env:GFORMBOT_PICKER_TITLE
$dialog.Filter = 'CSV files (*.csv)|*.csv'
$dialog.CheckFileExists = $true
if ($dialog.ShowDialog()) { [Console]::Write($dialog.FileName) }
"""
_MACOS_SCRIPT = b"""
on run argv
    try
        return POSIX path of (choose file with prompt (item 1 of argv) of type {"csv"})
    on error messageText number errorNumber
        if errorNumber is -128 then return ""
        error messageText number errorNumber
    end try
end run
"""
_PORTAL_NAME = "org.freedesktop.portal.Desktop"
_PORTAL_PATH = "/org/freedesktop/portal/desktop"
_REQUEST_INTERFACE = "org.freedesktop.portal.Request"
_OPEN_TIMEOUT = 5


class PickerUnavailable(ValueError):
    """The system file chooser could not be opened or used."""


def _desktop_command():
    if sys.platform == "win32":
        return str(
            Path(os.environ.get("SystemRoot", r"C:\Windows"))
            / "System32/WindowsPowerShell/v1.0/powershell.exe"
        )
    if sys.platform == "darwin":
        return "/usr/bin/osascript"
    return None


def available():
    """Check prerequisites without launching a dialog or connecting to the desktop."""
    if command := _desktop_command():
        return os.access(command, os.X_OK)
    return (
        sys.platform == "linux"
        and bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
        and bool(os.environ.get("DBUS_SESSION_BUS_ADDRESS"))
        and find_spec("jeepney") is not None
    )


def _run_dialog(arguments, **options):
    try:
        process = subprocess.run(
            arguments, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False, **options
        )
        if process.returncode == 0:
            return process.stdout.decode("utf-8").removesuffix("\n").removesuffix("\r") or None
    except (OSError, UnicodeError):
        pass
    raise PickerUnavailable("The system file dialog could not be opened.")


def _pick_windows(command, title):
    return _run_dialog(
        [command, "-NoProfile", "-NonInteractive", "-STA", "-Command", _WINDOWS_SCRIPT],
        stdin=subprocess.DEVNULL,
        env={**os.environ, "GFORMBOT_PICKER_TITLE": title},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _pick_macos(command, title):
    return _run_dialog([command, "-", title], input=_MACOS_SCRIPT)


def _portal_result(body):
    if len(body) == 2:
        status, data = body
        if status == 1:
            return None
        if status == 0 and isinstance(data, dict):
            value = data.get("uris")
            if (
                isinstance(value, tuple)
                and len(value) == 2
                and value[0] == "as"
                and isinstance(value[1], list)
                and len(value[1]) == 1
                and isinstance(uri_text := value[1][0], str)
            ):
                try:
                    uri = urlsplit(uri_text)
                    path = os.fsdecode(unquote_to_bytes(uri.path))
                except ValueError:
                    pass
                else:
                    if (
                        uri.scheme == "file"
                        and uri.netloc in {"", "localhost"}
                        and not (uri.query or uri.fragment)
                        and path.startswith("/")
                        and "\0" not in path
                    ):
                        return path
    raise PickerUnavailable("The desktop file chooser did not return a local CSV path.")


def _pick_linux(title):
    from jeepney import DBusAddress, DBusErrorResponse, HeaderFields, MatchRule, new_method_call
    from jeepney.io.blocking import open_dbus_connection
    from jeepney.wrappers import unwrap_msg

    try:
        with open_dbus_connection(auth_timeout=_OPEN_TIMEOUT) as connection:
            bus = connection.bus_proxy
            (running,) = bus.NameHasOwner(_PORTAL_NAME, _timeout=_OPEN_TIMEOUT)
            if not running:
                bus.StartServiceByName(_PORTAL_NAME, _timeout=_OPEN_TIMEOUT)
            (owner,) = bus.GetNameOwner(_PORTAL_NAME, _timeout=_OPEN_TIMEOUT)
            portal = DBusAddress(_PORTAL_PATH, owner, "org.freedesktop.portal.FileChooser")
            token = f"gformbot_{uuid4().hex}"
            sender = connection.unique_name[1:].replace(".", "_")
            handle = f"{_PORTAL_PATH}/request/{sender}/{token}"
            response_rule = MatchRule(
                type="signal",
                sender=owner,
                interface=_REQUEST_INTERFACE,
                member="Response",
                path_namespace=f"{_PORTAL_PATH}/request",
            )
            stopped_rule = MatchRule(
                type="signal",
                sender="org.freedesktop.DBus",
                interface="org.freedesktop.DBus",
                member="NameOwnerChanged",
            )
            stopped_rule.add_arg_condition(0, _PORTAL_NAME)
            stopped_rule.add_arg_condition(1, owner)
            for rule in (response_rule, stopped_rule):
                bus.AddMatch(rule, _timeout=_OPEN_TIMEOUT)
            options = {
                "handle_token": ("s", token),
                "filters": ("a(sa(us))", [("CSV files", [(0, "*.[cC][sS][vV]")])]),
            }
            call = new_method_call(portal, "OpenFile", "ssa{sv}", ("", title, options))
            events = deque()
            # Install the filter before OpenFile so an immediate response is not lost.
            with (
                connection.filter(response_rule, queue=events),
                connection.filter(stopped_rule, queue=events),
            ):
                try:
                    (returned,) = unwrap_msg(connection.send_and_get_reply(call, timeout=_OPEN_TIMEOUT))
                    if not isinstance(returned, str) or not returned.startswith(f"{_PORTAL_PATH}/request/"):
                        raise PickerUnavailable("The desktop file chooser returned an invalid request.")
                    handle = returned
                    while True:
                        event = connection.recv_until_filtered(events)
                        fields = event.header.fields
                        if fields.get(HeaderFields.sender) == "org.freedesktop.DBus":
                            raise PickerUnavailable("The desktop file chooser closed unexpectedly.")
                        if fields.get(HeaderFields.path) == handle:
                            return _portal_result(event.body)
                except (KeyboardInterrupt, TimeoutError):
                    with suppress(OSError, RuntimeError, DBusErrorResponse, ValueError):
                        request = DBusAddress(handle, owner, _REQUEST_INTERFACE)
                        connection.send_and_get_reply(new_method_call(request, "Close"), timeout=1)
                    raise
    except PickerUnavailable:
        raise
    except (DBusErrorResponse, KeyError, OSError, RuntimeError, ValueError):
        raise PickerUnavailable("The Linux desktop file chooser could not be opened.") from None


def pick_csv(title):
    """Return a selected path or None when the user cancels the dialog."""
    if not available():
        raise PickerUnavailable("The system file chooser is unavailable.")
    if sys.platform == "win32":
        return _pick_windows(_desktop_command(), title)
    if sys.platform == "darwin":
        return _pick_macos(_desktop_command(), title)
    return _pick_linux(title)
