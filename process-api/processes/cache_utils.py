"""Shared in-memory TTL cache used by all PAVICS and MSC backends."""

from __future__ import annotations

import threading
import time
from typing import Generic, TypeVar

T = TypeVar("T")


class TTLCache(Generic[T]):
    """In-memory cache with per-entry TTL eviction on read."""

    def __init__(self, ttl: int) -> None:
        self._ttl = ttl
        self._store: dict[str, tuple[float, T]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> T | None:
        """Return the value for ``key``, or None when it is missing or expired."""
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            timestamp, value = entry
            if time.monotonic() - timestamp > self._ttl:
                del self._store[key]
                return None
            return value

    def set(self, key: str, value: T) -> None:
        """Store ``value`` under ``key``, restarting its TTL."""
        with self._lock:
            self._store[key] = (time.monotonic(), value)

    def clear(self) -> None:
        """Drop every entry."""
        with self._lock:
            self._store.clear()
