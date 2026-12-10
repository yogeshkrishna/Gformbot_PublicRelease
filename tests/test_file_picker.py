"""Exercise native picker invocation without opening a desktop dialog."""

from types import SimpleNamespace

import pytest

from gformbot import file_picker


def test_windows_picker_returns_a_unicode_path_with_title_passed_as_data(monkeypatch):
    path = r"C:\Users\Yogesh\ré sumé.csv"
    title = "Pick a CSV: 'test'"

    def run(arguments, **options):
        assert arguments[:4] == ["powershell.exe", "-NoProfile", "-NonInteractive", "-STA"]
        assert "Microsoft.Win32.OpenFileDialog" in arguments[-1]
        assert title not in arguments[-1]
        assert options["env"]["GFORMBOT_PICKER_TITLE"] == title
        return SimpleNamespace(returncode=0, stdout=path.encode())

    monkeypatch.setattr(file_picker.subprocess, "run", run)
    assert file_picker._pick_windows("powershell.exe", title) == path


def test_macos_picker_passes_the_title_as_an_argument(monkeypatch):
    title = "Pick a CSV: 'test'"
    path = "/Users/yogesh/ré sumé.csv"

    def run(arguments, **options):
        assert arguments == ["/usr/bin/osascript", "-", title]
        assert b"choose file" in options["input"]
        assert title.encode() not in options["input"]
        return SimpleNamespace(returncode=0, stdout=(path + "\n").encode())

    monkeypatch.setattr(file_picker.subprocess, "run", run)
    assert file_picker._pick_macos("/usr/bin/osascript", title) == path


@pytest.mark.parametrize("returncode", [0, 1])
def test_native_empty_selection_distinguishes_cancellation_and_failure(monkeypatch, returncode):
    monkeypatch.setattr(
        file_picker.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=returncode, stdout=b"")
    )
    if returncode:
        with pytest.raises(file_picker.PickerUnavailable):
            file_picker._pick_macos("/usr/bin/osascript", "Pick a CSV")
    else:
        assert file_picker._pick_macos("/usr/bin/osascript", "Pick a CSV") is None


@pytest.mark.parametrize(
    ("uri", "path"),
    [
        ("file:///tmp/forms%20⌘.csv", "/tmp/forms ⌘.csv"),
        ("file://localhost/tmp/forms%23data.csv", "/tmp/forms#data.csv"),
    ],
)
def test_portal_returns_decoded_local_paths(uri, path):
    assert file_picker._portal_result((0, {"uris": ("as", [uri])})) == path
    assert file_picker._portal_result((1, {})) is None


@pytest.mark.parametrize(
    "response",
    [
        (0, {"uris": ("as", ["file://network/tmp/data.csv"])}),
        (0, {"uris": ("as", ["https://example.test/data.csv"])}),
        (0, {"uris": ("as", ["file:///tmp/data%00.csv"])}),
        (0, {"uris": ("as", ["file:///tmp/data.csv?other=1"])}),
        (0, {"uris": ("as", ["file:///tmp/data.csv", "file:///tmp/other.csv"])}),
        (0, {"uris": ("as", "file:///tmp/data.csv")}),
        (0, {"uris": ("a{sv}", {})}),
        (2, {}),
    ],
)
def test_portal_rejects_nonlocal_or_unsuccessful_selections(response):
    with pytest.raises(file_picker.PickerUnavailable):
        file_picker._portal_result(response)


def test_linux_without_desktop_or_session_bus_uses_path_prompt(monkeypatch):
    monkeypatch.setattr(file_picker.sys, "platform", "linux")
    for variable in ("DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS"):
        monkeypatch.delenv(variable, raising=False)
    assert file_picker.available() is False
    with pytest.raises(file_picker.PickerUnavailable):
        file_picker.pick_csv("Pick a CSV")
