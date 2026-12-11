"""Remove only unchanged output files owned by a completed response plan."""

import hashlib
import json
from pathlib import Path
from stat import FILE_ATTRIBUTE_REPARSE_POINT, S_ISREG

# Old "command" plans did not distinguish prepare from temporary execution.
_TEMPORARY_SOURCES = {"prepared", "fresh", "reference", "enlarge", "own", "random", "edited", "generate"}


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _file_stamp(path):
    info = path.stat(follow_symlinks=False)
    if not S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"Expected a regular CSV file: {path}")
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def describe(paths, directory):
    directory = Path(directory).resolve()
    result = []
    for path in paths:
        path = Path(path)
        if path.suffix.lower() != ".csv" or path.is_symlink() or path.resolve().parent != directory:
            raise ValueError("Generated CSV and response plan must share an output directory.")
        stamp = _file_stamp(path)
        checksum = digest(path)
        if _file_stamp(path) != stamp:
            raise ValueError(f"Generated CSV changed while saving the response plan: {path}")
        result.append({"name": path.name, "sha256": checksum, "stamp": stamp})
    return result


def is_temporary_plan(path, payload):
    """Recognize the original location of a disposable plan."""
    source = payload.get("source")
    if payload.get("cleanup_on_success") is not True or not isinstance(source, str):
        return False
    if source not in _TEMPORARY_SOURCES:
        return False
    owner = payload.get("owner_path")
    return isinstance(owner, str) and Path(owner) == path


def cleanup_csvs(plan, payload, files):
    """Delete unchanged generated CSVs without touching the input CSV."""
    removed, preserved = [], []
    directory = plan.resolve().parent
    source = payload.get("config", {}).get("pool_file")
    source = (directory / source).resolve() if source else None
    if not isinstance(files, list):
        return removed, [plan]
    for item in files:
        name = item.get("name", "") if isinstance(item, dict) else ""
        if not isinstance(name, str) or not name or "\\" in name or Path(name).name != name:
            return removed, [plan]
        path = directory / name
        if (
            path.suffix.lower() != ".csv"
            or path.is_symlink()
            or path.resolve().parent != directory
            or path.resolve() == source
        ):
            preserved.append(path)
            continue
        try:
            stamp = item.get("stamp")
            if _file_stamp(path) != stamp or digest(path) != item.get("sha256") or _file_stamp(path) != stamp:
                preserved.append(path)
                continue
            path.unlink()
            removed.append(path)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            preserved.append(path)
    return removed, preserved


def cleanup(plan, expected_digest):
    """Return removed and preserved paths; never scan or delete input data."""
    from .locking import file_lock
    from .state import Journal, batch_id

    plan = Path(plan)
    removed, preserved = [], []
    try:
        with file_lock(plan):
            if plan.is_symlink():
                return removed, [plan]
            raw = plan.read_bytes()
            if hashlib.sha256(raw).hexdigest() != expected_digest:
                return removed, [plan]
            payload = json.loads(raw.decode("utf-8-sig"))
            if payload.get("kind") != "gformbot-run" or payload.get("schema_version") not in (1, 2):
                return removed, [plan]
            owner = plan.resolve()
            if not is_temporary_plan(owner, payload):
                return removed, preserved

            journal = Journal(batch_id(payload))
            files = journal.plan_files(owner)
            if files is None:
                return removed, [plan]
            responses = payload.get("responses")
            submitted = payload.get("submitted_indices", [])
            if (
                not isinstance(responses, list)
                or not responses
                or not isinstance(submitted, list)
                or any(type(index) is not int for index in submitted)
                or sorted(submitted) != list(range(1, len(responses) + 1))
            ):
                return removed, [plan]
            outcomes = journal.states()
            if any(outcomes.get(index) != "confirmed" for index in submitted):
                return removed, [plan]
            removed, preserved = cleanup_csvs(owner, payload, files)
            # Preserve the plan when a changed or inaccessible CSV needs review.
            if preserved and plan not in preserved:
                preserved.append(plan)
            elif not preserved:
                if plan.is_symlink() or plan.resolve() != owner or digest(plan) != expected_digest:
                    return removed, [plan]
                plan.unlink()
                removed.append(plan)
                journal.forget_plan_files(owner)
    except (OSError, ValueError, TypeError, AttributeError):
        preserved.append(plan)
    return removed, preserved
