"""Tests for processes.file_lock.exclusive_file_lock across processes."""

from __future__ import annotations

import fcntl
import json
import multiprocessing
import os
import signal
from pathlib import Path

import pytest
from process_api.test.file_lock_helpers import hold_lock, hold_lock_forever
from processes.file_lock import exclusive_file_lock

pytestmark = pytest.mark.unit

HOLD_SECONDS = 1.0


def _hold_concurrently(
    lock_paths: list[Path], runs_log: Path
) -> list[dict[str, float]]:
    ctx = multiprocessing.get_context("spawn")
    start_together = ctx.Barrier(len(lock_paths))
    children = [
        ctx.Process(
            target=hold_lock,
            args=(str(lock_path), str(runs_log), HOLD_SECONDS, start_together),
        )
        for lock_path in lock_paths
    ]
    try:
        for child in children:
            child.start()
        for child in children:
            child.join(timeout=60)
    finally:
        for child in children:
            if child.is_alive():
                child.kill()
                child.join()
    assert [child.exitcode for child in children] == [0] * len(children)
    runs = [json.loads(line) for line in runs_log.read_text().splitlines()]
    return sorted(runs, key=lambda run: run["start"])


def test_same_path_holders_do_not_overlap(tmp_path: Path) -> None:
    lock_path = tmp_path / "a.lock"

    first, second = _hold_concurrently([lock_path, lock_path], tmp_path / "runs.jsonl")

    assert second["start"] >= first["end"]


def test_different_paths_overlap(tmp_path: Path) -> None:
    first, second = _hold_concurrently(
        [tmp_path / "a.lock", tmp_path / "b.lock"], tmp_path / "runs.jsonl"
    )

    assert second["start"] < first["end"]


def test_lock_file_is_kept_after_release(tmp_path: Path) -> None:
    lock_path = tmp_path / "a.lock"

    with exclusive_file_lock(lock_path):
        pass

    assert lock_path.exists()


def test_killed_holder_does_not_block_the_next_taker(tmp_path: Path) -> None:
    """The kernel drops a dead holder's lock: a non-blocking take succeeds
    instead of raising BlockingIOError."""
    lock_path = tmp_path / "a.lock"
    ctx = multiprocessing.get_context("spawn")
    holding = ctx.Event()
    holder = ctx.Process(target=hold_lock_forever, args=(str(lock_path), holding))
    holder.start()
    try:
        assert holding.wait(timeout=30), "holder never took the lock"
        os.kill(holder.pid, signal.SIGKILL)
        holder.join(timeout=10)
    finally:
        if holder.is_alive():
            holder.kill()
            holder.join()

    with lock_path.open("a") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
