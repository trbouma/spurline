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
    def configure_retention(self, gift_wrap_days: int) -> None:
        """Set the instance policy before background work or requests begin."""
        ...

    async def prune_events(self, now: int, batch_size: int) -> int:
        """Delete a bounded batch per retention policy, including search indexes."""
        ...

    async def read_statistics(self) -> dict | None: ...

    async def refresh_statistics(self, interval: int, timeout: int) -> None: ...

    async def count_events(self) -> int:
        """Count all stored events, including hidden historical records."""
        ...

    async def save(self, event: StoredEvent) -> bool:
        """Commit an event and its tags/deletions atomically; False for duplicates."""
        ...

    async def query(self, filters: list[dict[str, Any]], *, read_scope=None) -> list[StoredEvent]:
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

    def configure_retention(self, gift_wrap_days):
        from .retention import policies
        policies(gift_wrap_days)
        self._store.gift_wrap_retention_days = gift_wrap_days

    async def prune_events(self, now, batch_size):
        try:
            return await asyncio.to_thread(self._store.prune_events, now, batch_size)
        except sqlite3.Error as exc:
            raise StorageError('SQLite retention failed') from exc

    async def save(self, event: StoredEvent) -> bool:
        try:
            return await asyncio.to_thread(self._store.save, event)
        except (sqlite3.Error, OverflowError) as exc:
            raise StorageError("SQLite save failed") from exc

    async def query(self, filters: list[dict[str, Any]], *, read_scope=None) -> list[StoredEvent]:
        try:
            if read_scope is not None:
                return await asyncio.to_thread(self._store.query, filters, int(time.time()), read_scope)
            return await asyncio.to_thread(self._store.query, filters, int(time.time()))
        except (sqlite3.Error, OverflowError) as exc:
            raise StorageError("SQLite query failed") from exc

    async def close(self) -> None:
        await asyncio.to_thread(self._store.close)

    async def count_events(self) -> int:
        try:
            return await asyncio.to_thread(self._store.count_events)
        except sqlite3.Error as exc:
            raise StorageError('SQLite count failed') from exc

    async def read_statistics(self):
        try:
            return await asyncio.to_thread(self._store.read_statistics)
        except sqlite3.Error as exc:
            raise StorageError('SQLite statistics read failed') from exc

    async def refresh_statistics(self, interval, timeout):
        try:
            return await asyncio.to_thread(self._store.refresh_statistics, interval, timeout)
        except sqlite3.Error as exc:
            raise StorageError('SQLite statistics refresh failed') from exc
