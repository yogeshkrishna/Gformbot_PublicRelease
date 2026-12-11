"""Remember preview locations; the saved plan remains the source of truth."""

import json
import os
from pathlib import Path


def index_path():
    base = os.environ.get("LOCALAPPDATA") if os.name == "nt" else os.environ.get("XDG_STATE_HOME")
    return (Path(base) if base else Path.home() / ".local" / "state") / "gformbot" / "previews.json"


def submission_lock_path(identity):
    return index_path().with_name("submission-locks") / identity


def _remembered():
    try:
        values = json.loads(index_path().read_text(encoding="utf-8"))
        return [Path(p) for p in values if isinstance(p, str)] if isinstance(values, list) else []
    except (OSError, ValueError):
        return []


def remember(path):
    from .locking import file_lock
    from .state import atomic_json

    target = index_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(target, timeout=5):
        paths = {str(p.resolve()) for p in _remembered() if p.is_file()}
        if Path(path).is_file():
            paths.add(str(Path(path).resolve()))
        atomic_json(target, sorted(paths))


def prune(*, forget=()):
    """Drop missing files and the requested references, keeping any files on disk."""
    from .locking import file_lock
    from .state import atomic_json

    target = index_path()
    if not target.is_file() or target.is_symlink():
        return 0
    with file_lock(target, timeout=5):
        if not target.is_file() or target.is_symlink():
            return 0
        paths = _remembered()
        existing = [path for path in paths if path.is_file()]
        kept = [str(path) for path in existing if path not in forget]
        if len(kept) < len(paths):
            atomic_json(target, kept)
        return len(existing) - len(kept)


def candidates(*, remembered=None):
    """Find saved paths and mark which are known response plans before reading them."""
    paths = {
        p.resolve(): p.name.startswith("gformbot-responses")
        for p in Path.cwd().glob("*.json")
        if p.is_file() and not p.is_symlink()
    }
    if remembered is None:
        remembered = _remembered()
    paths.update((p.resolve(), True) for p in remembered if p.is_file() and not p.is_symlink())
    return paths


def available():
    return sorted(candidates())
