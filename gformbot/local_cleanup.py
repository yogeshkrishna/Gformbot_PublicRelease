"""Explicit cleanup of managed files and confirmed batch selections."""

import json
from contextlib import ExitStack
from hashlib import sha256
from uuid import UUID

from . import previews
from .ai_draft import Draft, saved_paths
from .artifacts import cleanup_csvs, digest, is_temporary_plan
from .config import DEFAULT_CONFIG_NAME, DEFAULT_LOG_NAME, clean_path, config_from_dict, load_config
from .inspector import clean_url, schema_fingerprint
from .locking import file_lock
from .state import Journal, batch_id


def _readable(path):
    return not path.is_symlink() and path.is_file()


def _delete_unchanged(path, expected):
    if not _readable(path) or digest(path) != expected:
        raise ValueError(f"{path} changed before it could be removed.")
    path.unlink()


def _delete_plan(path, expected, payload, *, temporary, selected):
    config = config_from_dict(payload["config"], log_file=DEFAULT_LOG_NAME)
    if schema_fingerprint(config) != payload["form_fingerprint"]:
        raise ValueError("The form configuration inside a saved batch changed.")
    identity = batch_id(payload)
    lock = previews.submission_lock_path(identity)
    lock.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(lock), file_lock(path):
        if not _readable(path) or path.resolve() != path or digest(path) != expected:
            raise ValueError("The saved batch changed before it could be removed.")
        from .scheduled import require_available

        journal = Journal(identity)
        with journal._database() as connection:
            require_available(connection, identity)
        files = journal.plan_files(path) if temporary else None
        if files is None and not selected:
            return False
        if files is not None:
            _, preserved = cleanup_csvs(path, payload, files)
            if preserved:
                # Keep the plan to explain which changed files were kept.
                raise ValueError("Associated CSV files are changed or inaccessible.")
        _delete_unchanged(path, expected)
        if files is not None:
            journal.forget_plan_files(path)
        return True


def clear_batches(*, displayed=None):
    """Return counts of deleted files, cleanup failures, and forgotten plans."""
    removed = skipped = 0
    remembered = set() if previews.index_path().is_symlink() else set(previews._remembered())
    preserved = {}
    shown = displayed or {}
    candidates = previews.candidates(remembered=remembered)
    candidates.update(dict.fromkeys(shown, True))
    for path, known in candidates.items():
        if not _readable(path):
            skipped += path in shown and (path.exists() or path.is_symlink())
            continue
        try:
            raw = path.read_bytes()
            payload = json.loads(raw.decode("utf-8-sig"))
        except (OSError, ValueError, RecursionError):
            skipped += known and path.exists()
            continue
        try:
            if not isinstance(payload, dict) or payload.get("kind") != "gformbot-run":
                skipped += path in shown
                continue
            if payload.get("schema_version") not in (1, 2):
                raise ValueError("Unknown response plan format.")
            temporary = is_temporary_plan(path, payload)
            expected = shown.get(path)
            if (temporary or expected is not None) and _delete_plan(
                path,
                expected or sha256(raw).hexdigest(),
                payload,
                temporary=temporary,
                selected=expected is not None,
            ):
                removed += 1
            elif displayed is None and path in remembered:
                lock = previews.submission_lock_path(batch_id(payload))
                preserved.setdefault(lock, set()).add(path)
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            skipped += path.exists()

    for path in saved_paths():
        if not _readable(path) or path.parent.is_symlink():
            continue
        try:
            draft = Draft.read(path)
            with file_lock(Draft.resume_lock_path(path)), file_lock(Draft.active_lock_path(path)):
                if draft.finish(include_copies=True):
                    removed += 1
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            skipped += path.exists()
    forget = set()
    with ExitStack() as locks:
        for lock, paths in preserved.items():
            try:
                lock.parent.mkdir(parents=True, exist_ok=True)
                locks.enter_context(file_lock(lock))
                from .scheduled import require_available

                with Journal(lock.name)._database() as connection:
                    require_available(connection, lock.name)
            except (OSError, ValueError):
                skipped += len(paths)
            else:
                forget.update(paths)
        forgotten = previews.prune(forget=forget)
    return removed, skipped, forgotten


def reset_config(path):
    """Remove one validated form configuration and return whether it existed."""
    target = clean_path(path)
    if not target.exists() and not target.is_symlink():
        return False
    if not _readable(target):
        raise ValueError(f"Cannot reset {target}. Choose a regular GFormBot config file.")
    expected = digest(target)
    try:
        load_config(target)
    except ValueError:
        if target.name != DEFAULT_CONFIG_NAME or not _recognized_config(target):
            raise
    with file_lock(target, timeout=5):
        if not target.exists() and not target.is_symlink():
            return False
        _delete_unchanged(target, expected)
    return True


def _recognized_config(path):
    import yaml

    try:
        value = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
        return (
            isinstance(value, dict)
            and isinstance(value.get("questions"), list)
            and isinstance(value.get("url"), str)
            and "run_settings" in value
            and bool(clean_url(value.get("url"), allow_short=False))
        )
    except (TypeError, ValueError, yaml.YAMLError):
        return False


def _timing_file(path, value):
    return (
        UUID(path.stem).hex == path.stem
        and isinstance(value, dict)
        and set(value) == {"completed", "wall_ms", "phase_ms", "worker_wait_ms", "requests"}
    )


def reset_preferences():
    """Remove app preferences and recognized timing records, reporting blocked paths."""
    state = previews.index_path().parent
    timing = state / "ai-timing"
    paths = [(state / name, False) for name in ("submission-mode.json", "api-profile.json")]
    if not timing.is_symlink():
        paths.extend((path, True) for path in timing.glob("*.json"))
    removed, kept = 0, []
    for path, timing_record in paths:
        try:
            if not _readable(path):
                if not timing_record and (path.exists() or path.is_symlink()):
                    kept.append(path)
                continue
            raw = path.read_bytes()
            if timing_record:
                try:
                    if not _timing_file(path, json.loads(raw.decode("utf-8-sig"))):
                        continue
                except (ValueError, RecursionError):
                    continue
            with file_lock(path, timeout=5):
                _delete_unchanged(path, sha256(raw).hexdigest())
            removed += 1
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            if path.exists() or path.is_symlink():
                kept.append(path)
    return removed, kept
