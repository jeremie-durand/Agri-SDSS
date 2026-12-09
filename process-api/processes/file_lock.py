"""Exclusive advisory file locks shared by the processes that cache on disk."""

from __future__ import annotations

import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def exclusive_file_lock(lock_path: str | os.PathLike[str]) -> Iterator[None]:
    """Hold an exclusive flock on lock_path for the duration of the block.

    The lock file is created if missing and never deleted: unlinking it while
    another process waits on it would let a third process lock a new inode and
    run alongside the waiter. The kernel releases the lock when its holder
    dies, so a killed process never blocks the next one. flock serializes
    processes on one host only; it does not hold across hosts or on NFS.
    """
    with Path(lock_path).open("a") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)
