"""Optional Windows Credential Manager access and a non-secret profile shortcut."""

import hashlib
import json
import sys

from .api_key import ApiKey
from .api_options import ApiOptions
from .previews import index_path

_SERVICE = "gformbot.ai-api.v1:"
_ACCOUNT = "api-key"
_PROFILE_LIMIT = 8192


def _service(options):
    return _SERVICE + hashlib.sha256(options.credential_scope.encode("utf-8")).hexdigest()


class ApiVault:
    def __init__(self, backend, *, missing_error=()):
        self._backend, self._missing_error = backend, missing_error

    def load(self, options):
        try:
            value = self._backend.get_password(_service(options), _ACCOUNT)
            return None if value is None else ApiKey(value)
        except Exception:
            raise ValueError("Could not read the saved API key from Windows Credential Manager.") from None

    def save(self, options, key):
        try:
            self._backend.set_password(_service(options), _ACCOUNT, key.for_storage())
        except Exception:
            raise ValueError("Could not save the API key in Windows Credential Manager.") from None

    def forget(self, options):
        try:
            self._backend.delete_password(_service(options), _ACCOUNT)
            return True
        except self._missing_error:
            return False
        except Exception:
            raise ValueError("Could not remove the saved API key from Windows Credential Manager.") from None


def open_vault():
    """Select the Windows backend directly; never use a default or fallback backend."""
    if sys.platform != "win32":
        return None
    try:
        from keyring.backends.Windows import WinVaultKeyring
        from keyring.errors import PasswordDeleteError

        backend = WinVaultKeyring()
        if backend.priority <= 0:
            return None
        backend.persist = "local machine"
        return ApiVault(backend, missing_error=PasswordDeleteError)
    except Exception:
        return None


def _profile_path():
    return index_path().with_name("api-profile.json")


def last_profile():
    """Read only bounded, validated provider settings; invalid shortcuts are ignored."""
    try:
        path = _profile_path()
        if path.is_symlink():
            return None
        with path.open("rb") as handle:
            raw = handle.read(_PROFILE_LIMIT + 1)
        return ApiOptions.from_dict(json.loads(raw)) if len(raw) <= _PROFILE_LIMIT else None
    except (OSError, ValueError, TypeError, RecursionError):
        return None


def remember_profile(options):
    from .locking import file_lock
    from .state import atomic_json

    try:
        settings = ApiOptions.from_dict(options.to_dict()).to_dict()
        path = _profile_path()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with file_lock(path, timeout=5):
            atomic_json(path, settings, compact=True)
    except (OSError, ValueError, TypeError):
        raise ValueError("Could not remember the API settings on this computer.") from None


def clear_profile(options):
    """Do not remove a shortcut for another credential destination."""
    from .locking import file_lock

    try:
        path = _profile_path()
        if not path.parent.exists():
            return
        with file_lock(path, timeout=5):
            saved = last_profile()
            if saved is not None and saved.credential_scope == options.credential_scope:
                path.unlink(missing_ok=True)
    except (OSError, ValueError):
        raise ValueError("Could not remove the remembered API settings from this computer.") from None
