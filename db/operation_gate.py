"""Coordinate handlers and restore across processes without using the query pool."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite
import asyncpg
from sqlalchemy.engine import URL

_LOCK = 1957685303


class OperationGate:
    def __init__(self, url: URL) -> None:
        self._url = url
        self._condition = asyncio.Condition()
        self._readers = 0
        self._writers = 0
        self._shared = None
        self._local_writer = asyncio.Lock()
        self._pool = None
        self._pool_lock = asyncio.Lock()

    async def _pg_pool(self):
        async with self._pool_lock:
            if self._pool is None:
                dsn = self._url.set(drivername="postgresql").render_as_string(hide_password=False)
                self._pool = await asyncpg.create_pool(dsn, min_size=0, max_size=2, timeout=30)
            return self._pool

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()

    @asynccontextmanager
    async def _lock(self, *, exclusive: bool):
        if self._url.get_backend_name() == "postgresql":
            pool = await self._pg_pool()
            async with pool.acquire() as connection:
                fn = "pg_advisory_lock" if exclusive else "pg_advisory_lock_shared"
                await connection.execute(f"SELECT {fn}($1)", _LOCK, timeout=300)
                yield
        elif self._url.database and self._url.database != ":memory:":
            path = Path(f"{Path(self._url.database).resolve()}.operation-lock.sqlite")
            async with aiosqlite.connect(path, timeout=300) as connection:
                # A separate SQLite file keeps the application WAL independent.
                await connection.execute("BEGIN EXCLUSIVE" if exclusive else "BEGIN")
                if not exclusive:
                    async with connection.execute("SELECT name FROM sqlite_schema") as result:
                        await result.fetchone()
                yield
        else:
            yield

    @asynccontextmanager
    async def operation(self):
        async with self._condition:
            await self._condition.wait_for(lambda: self._writers == 0)
            if self._readers == 0:
                shared = self._lock(exclusive=False)
                await shared.__aenter__()
                self._shared = shared
            self._readers += 1
        try:
            yield
        finally:
            async with self._condition:
                self._readers -= 1
                try:
                    if not self._readers:
                        await self._shared.__aexit__(None, None, None)
                finally:
                    self._condition.notify_all()

    @asynccontextmanager
    async def restoration(self):
        async with self._condition:
            self._writers += 1
        try:
            async with self._local_writer:
                async with self._condition:
                    await self._condition.wait_for(lambda: self._readers == 0)
                async with self._lock(exclusive=True):
                    yield
        finally:
            async with self._condition:
                self._writers -= 1
                self._condition.notify_all()
