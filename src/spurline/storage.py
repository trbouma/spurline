"""Async storage boundary shared by relay backends."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path
from typing import Any, Protocol

from .events import StoredEvent
from .store import EventStore


class StorageError(Exception):
    """A backend operation failed; publication may need reconciliation."""


class EventStorage(Protocol):
    async def count_events(self) -> int:
        """Count all stored events, including hidden historical records."""
        ...

    async def save(self, event: StoredEvent) -> bool:
        """Commit an event and its tags/deletions atomically; False for duplicates."""
        ...

    async def query(self, filters: list[dict[str, Any]]) -> list[StoredEvent]:
        """Return visible replacement winners, timestamp descending and ID ascending."""
        ...

    async def close(self) -> None:
        """Release backend resources after outstanding operations finish."""
        ...


class WitnessStore(Protocol):
    """Optional synchronous capability called by the witness worker in threads."""

    def save(self, event: StoredEvent, *, witness_job=None, queue_limit=1000, completed=None) -> bool:
        """Atomically persist the event with job acceptance or receipt completion."""
        ...

    def query(self, filters: list[dict[str, Any]]) -> list[StoredEvent]: ...

    def witness_rows(self, digest=None):
        """Return a job by digest, or bounded pending/unbroadcast durable work."""
        ...

    def witness_update(self, digest, *, unavailable=False) -> None:
        """Mark pending work unavailable, or mark its receipt broadcast."""
        ...

    def close(self) -> None: ...


class WitnessStorage(EventStorage, Protocol):
    witness_store: WitnessStore


class SQLiteStorage:
    """Keep synchronous SQLite work off the relay event loop."""

    def __init__(self, database_path: Path) -> None:
        self._store = EventStore(database_path)
        self.witness_store = self._store

    async def save(self, event: StoredEvent) -> bool:
        try:
            return await asyncio.to_thread(self._store.save, event)
        except (sqlite3.Error, OverflowError) as exc:
            raise StorageError("SQLite save failed") from exc

    async def query(self, filters: list[dict[str, Any]]) -> list[StoredEvent]:
        try:
            return await asyncio.to_thread(self._store.query, filters)
        except (sqlite3.Error, OverflowError) as exc:
            raise StorageError("SQLite query failed") from exc

    async def close(self) -> None:
        await asyncio.to_thread(self._store.close)

    async def count_events(self) -> int:
        try:
            return await asyncio.to_thread(self._store.count_events)
        except sqlite3.Error as exc:
            raise StorageError('SQLite count failed') from exc


class EventCountCache:
    """Coalesce dashboard counts, including failures, for one minute."""

    def __init__(self, store):
        self.store = store
        self.lock = asyncio.Lock()
        self.expires = 0.0
        self.value = None

    async def get(self):
        async with self.lock:
            if time.monotonic() >= self.expires:
                try:
                    count = getattr(self.store, 'count_events', None)
                    self.value = await count() if count else None
                except StorageError:
                    self.value = None
                self.expires = time.monotonic() + 60
            return self.value
