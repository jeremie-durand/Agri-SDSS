"""Child-process entry points for the file lock tests.

`spawn` children import their target by module path, so these functions live
in an importable module rather than in the test file.
"""

from __future__ import annotations

import json
import time
from multiprocessing.synchronize import Barrier, Event
from pathlib import Path

from processes.file_lock import exclusive_file_lock


def hold_lock(
    lock_path: str, runs_log: str, delay: float, start_together: Barrier
) -> None:
    """Take the lock once every sibling is ready, hold it for delay seconds and
    log when the hold started and ended."""
    start_together.wait(timeout=60)
    with exclusive_file_lock(lock_path):
        started = time.time()
        time.sleep(delay)
        ended = time.time()
    with Path(runs_log).open("a") as log:
        log.write(json.dumps({"start": started, "end": ended}) + "\n")


def hold_lock_forever(lock_path: str, holding: Event) -> None:
    """Take the lock, signal it, then wait to be killed."""
    with exclusive_file_lock(lock_path):
        holding.set()
        time.sleep(600)
