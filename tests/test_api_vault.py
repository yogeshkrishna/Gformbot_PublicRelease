"""Credential storage tests use only fake backends and temporary profile files."""

import json
import sys
from types import ModuleType

import pytest

from gformbot import api_vault
from gformbot.api_key import ApiKey
from gformbot.api_options import ApiOptions

SECRET = "synthetic-vault-key-xxxxxxxx"


class Missing(Exception):
    pass


class Backend:
    priority = 5
    persist = "enterprise"

    def __init__(self):
        self.items = {}

    def get_password(self, service, account):
        return self.items.get((service, account))

    def set_password(self, service, account, value):
        self.items[service, account] = value

    def delete_password(self, service, account):
        try:
            del self.items[service, account]
        except KeyError:
            raise Missing from None


@pytest.fixture
def options():
    return ApiOptions("custom", "model-a", endpoint="https://one.example/v1/chat/completions")


def test_saved_key_reuses_scope_without_crossing_provider_or_destination(options):
    backend = Backend()
    vault = api_vault.ApiVault(backend, missing_error=Missing)
    assert vault.load(options) is None
    vault.save(options, ApiKey(SECRET))
    same = ApiOptions("custom", "different-model", endpoint=options.endpoint)
    assert vault.load(same).for_storage() == SECRET
    for other in (
        ApiOptions("custom", options.model, endpoint="https://two.example/v1/chat/completions"),
        ApiOptions("custom", options.model, endpoint="https://one.example/other/chat/completions"),
        ApiOptions("custom-responses", options.model, endpoint=options.endpoint),
    ):
        assert vault.load(other) is None
    service, account = next(iter(backend.items))
    assert service.startswith("gformbot.") and options.endpoint not in service
    assert SECRET not in service + account


def test_overwrite_and_forget_include_unreadable_legacy_value(options):
    backend = Backend()
    vault = api_vault.ApiVault(backend, missing_error=Missing)
    assert vault.forget(options) is False
    vault.save(options, ApiKey(SECRET))
    vault.save(options, ApiKey(SECRET + "-replacement"))
    assert len(backend.items) == 1
    assert vault.load(options).for_storage() == SECRET + "-replacement"
    stored = next(iter(backend.items))
    backend.items[stored] = "invalid saved value"
    with pytest.raises(ValueError, match="Could not read"):
        vault.load(options)
    assert vault.forget(options) is True  # Deletion must not require parsing the old secret.
    assert vault.load(options) is None and vault.forget(options) is False


@pytest.mark.parametrize("operation", ["load", "save", "forget"])
def test_backend_failures_never_echo_credentials(options, operation, capsys):
    class Broken:
        def failure(self, *args):
            raise OSError("backend diagnostic " + SECRET)

        get_password = set_password = delete_password = failure

    with pytest.raises(ValueError) as caught:
        action = getattr(api_vault.ApiVault(Broken()), operation)
        action(options, ApiKey(SECRET)) if operation == "save" else action(options)
    assert SECRET not in str(caught.value)
    assert caught.value.__suppress_context__
    assert not capsys.readouterr().out


@pytest.fixture
def fake_windows_keyring(monkeypatch):
    modules = {
        name: ModuleType(name)
        for name in ("keyring", "keyring.backends", "keyring.backends.Windows", "keyring.errors")
    }
    modules["keyring.backends.Windows"].WinVaultKeyring = Backend
    modules["keyring.errors"].PasswordDeleteError = Missing
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(api_vault.sys, "platform", "win32")
    return modules["keyring.backends.Windows"]


def test_factory_explicitly_uses_machine_local_windows_backend(fake_windows_keyring):
    vault = api_vault.open_vault()
    assert isinstance(vault, api_vault.ApiVault)
    assert isinstance(vault._backend, Backend)
    assert vault._backend.persist == "local machine"


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_factory_does_not_initialize_windows_backend_on_other_platforms(
    monkeypatch, fake_windows_keyring, platform
):
    def unexpected():
        pytest.fail("Windows credential storage was initialized on another platform")

    fake_windows_keyring.WinVaultKeyring = unexpected
    monkeypatch.setattr(api_vault.sys, "platform", platform)
    assert api_vault.open_vault() is None


@pytest.mark.parametrize("failure", [ImportError, RuntimeError, OSError])
def test_unavailable_backend_has_no_fallback(fake_windows_keyring, failure):
    def unavailable():
        raise failure("Do not expose backend details")

    fake_windows_keyring.WinVaultKeyring = unavailable
    assert api_vault.open_vault() is None


def test_disabled_backend_is_not_used(fake_windows_keyring):
    class Disabled(Backend):
        priority = 0

    fake_windows_keyring.WinVaultKeyring = Disabled
    assert api_vault.open_vault() is None


@pytest.fixture
def profile_path(monkeypatch, tmp_path):
    monkeypatch.setattr(api_vault, "index_path", lambda: tmp_path / "state" / "previews.json")
    return tmp_path / "state" / "api-profile.json"


def test_profile_shortcut_contains_only_settings_and_clears_only_matching_scope(options, profile_path):
    assert api_vault.last_profile() is None
    api_vault.remember_profile(options)
    assert api_vault.last_profile() == options
    assert json.loads(profile_path.read_text(encoding="utf-8")) == options.to_dict()
    assert SECRET not in profile_path.read_text(encoding="utf-8")
    other = ApiOptions("custom", options.model, endpoint="https://two.example/v1/chat/completions")
    api_vault.clear_profile(other)
    assert api_vault.last_profile() == options
    api_vault.clear_profile(ApiOptions("custom", "different-model", endpoint=options.endpoint))
    assert not profile_path.exists()


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"{",
        b"[]",
        b"x" * 8193,
        b'{"provider":"unknown","model":"x"}',
        b'{"provider":"openai","model":"x","api_key":"must-not-load"}',
    ],
)
def test_invalid_or_oversized_profile_is_ignored(profile_path, raw):
    profile_path.parent.mkdir()
    profile_path.write_bytes(raw)
    assert api_vault.last_profile() is None


def test_profile_write_failure_preserves_previous_settings(options, profile_path, monkeypatch):
    from gformbot import state

    api_vault.remember_profile(options)

    def fail(*args, **kwargs):
        raise OSError("private backend diagnostic " + SECRET)

    monkeypatch.setattr(state, "atomic_json", fail)
    with pytest.raises(ValueError, match="Could not remember") as caught:
        api_vault.remember_profile(options)
    assert SECRET not in str(caught.value)
    assert api_vault.last_profile() == options
