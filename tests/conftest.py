import pytest

from gformbot import previews, updates, usage_reporting


@pytest.fixture(autouse=True)
def isolated_preview_index(monkeypatch, tmp_path):
    monkeypatch.setattr(usage_reporting, "ENDPOINT", "")
    monkeypatch.setattr(updates, "_latest_release", lambda: None)
    monkeypatch.setattr(previews, "index_path", lambda: tmp_path / "state" / "previews.json")


@pytest.fixture
def serial_mode():
    path = previews.index_path().with_name("submission-mode.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"mode":"serial"}', encoding="utf-8")
