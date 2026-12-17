"""Start the scheduled queue worker independently of the terminal."""

import os
import subprocess
import sys
from pathlib import Path
from threading import Thread


def start_worker() -> bool:
    """Launch a worker candidate. The queue lock is acquired by the worker."""
    if not sys.executable:
        raise OSError("Could not locate Python for scheduled submissions.")
    detach = (
        {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
        if os.name == "nt"
        else {"start_new_session": True}
    )
    process = subprocess.Popen(
        [sys.executable, "-m", "gformbot.scheduled"],
        # Resolve the worker from the same checkout or installed package as the CLI.
        cwd=Path(__file__).resolve().parent.parent,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **detach,
    )
    Thread(target=process.wait, name="gformbot-schedule-reaper", daemon=True).start()
    return True
