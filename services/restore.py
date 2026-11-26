"""Restore a data snapshot written by :mod:`services.backup`.

Two steps, both run by the Celery worker:

1. :meth:`RestoreService.stage` loads the file into a throw-away SQLite database
   created at the *backup's own* schema revision, then runs the normal Alembic
   migrations up to ``head``. Every constraint is checked there, and a backup
   taken before a future schema change is converted by exactly the same code
   that upgrades a live database — no hand-written converter to keep in sync.
   The current data is not touched; the admin sees the row counts and confirms.
2. :meth:`RestoreService.apply` replaces all application rows with the staged
   ones inside a single transaction: it either fully succeeds or changes nothing.

Logical PostgreSQL dumps are parsed as data. Uploaded SQL is never executed.
"""
from __future__ import annotations

import base64
import binascii
import gzip
import hashlib
import json
import shutil
import subprocess
import tempfile
import threading
import uuid
import zlib
from collections.abc import Awaitable, Callable
from datetime import datetime
from importlib import import_module
from itertools import groupby
from pathlib import Path

from sqlalchemy import MetaData, Table, create_engine, delete, event, func, select, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from core.clock import as_utc
from db.base import Base
from db.engine import Database
from db.migrations import known_revisions, upgrade
from db.models.delivery import AppliedRestore
from repositories.redis.restores import StagedRestore
from services.backup import DATA_FORMAT, DATA_VERSION, OPERATIONAL_TABLES
from services.dump_reader import parse_dump
from services.restore_error import RestoreError

IGNORED_TABLES = {"alembic_version", *OPERATIONAL_TABLES}
_MAX_LINE = 64 * 1024 * 1024
_BATCH = 1000


class RestoreService:
    def __init__(
        self, database: Database, directory: Path, *, max_bytes: int,
        pg_restore_path: str = "", pg_tool_timeout: int = 900,
    ) -> None:
        self._database = database
        self._directory = directory
        self._max_bytes = max_bytes
        self._pg_restore_path = pg_restore_path or "pg_restore"
        self._pg_tool_timeout = pg_tool_timeout

    # ---- step 1: validate into a staging database (synchronous, worker only) ----
    def stage(self, upload: Path) -> StagedRestore:
        self._directory.mkdir(parents=True, exist_ok=True)
        staging = (self._directory / f"staging-{uuid.uuid4().hex}.sqlite3").resolve()
        engine = create_engine(f"sqlite:///{staging}")
        event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
        try:
            revision, counts = self._build_staging(engine, upload)
        except BaseException:
            engine.dispose()  # release the file first (Windows cannot delete an open file)
            staging.unlink(missing_ok=True)
            raise
        engine.dispose()
        return StagedRestore(staging_path=str(staging), revision=revision, counts=counts)

    def _build_staging(self, engine, upload: Path) -> tuple[str, dict[str, int]]:
        try:
            with upload.open("rb") as raw, engine.begin() as connection:
                connection.exec_driver_sql("BEGIN")
                compressed = raw.peek(2).startswith(b"\x1f\x8b")
                if compressed:
                    with gzip.open(raw, "rb") as source:
                        header = self._stage_stream(connection, source)
                else:
                    header = self._stage_stream(connection, raw)
                upgrade(connection, "head")
                counts = {
                    table.name: connection.scalar(select(func.count()).select_from(table))
                    for table in Base.metadata.sorted_tables if table.name not in OPERATIONAL_TABLES
                }
        except RestoreError:
            raise
        except (EOFError, zlib.error, gzip.BadGzipFile, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise RestoreError("فایل فشرده یا متن آن خراب است.") from error
        except (IntegrityError, DataError, TypeError, ValueError, KeyError, AttributeError, binascii.Error) as error:
            # Duplicate keys, missing parents, wrong value types: bad data, not a bug.
            raise RestoreError(f"داده‌های بک‌آپ با هم سازگار نیستند: {type(error).__name__}") from error
        return header["revision"], counts

    def _stage_stream(self, connection: Connection, source) -> dict:
        prefix = source.peek(512)
        if prefix.startswith(b"PGDMP") or prefix[257:262] == b"ustar":
            with tempfile.TemporaryDirectory(dir=self._directory) as directory:
                archive = Path(directory) / "archive"
                with archive.open("wb") as output:
                    remaining = self._max_bytes
                    while chunk := source.read(min(1024 * 1024, remaining + 1)):
                        remaining -= len(chunk)
                        if remaining < 0:
                            raise RestoreError("حجم آرشیو بازشده بیش از حد مجاز است.")
                        output.write(chunk)
                return self._stage_archive(connection, archive)
        if prefix.lstrip().startswith(b"{"):
            header = self._read_header(source)
            upgrade(connection, header["revision"])
            self._load_rows(connection, source, header)
            return header
        return self._stage_sql(connection, source)

    def _stage_archive(self, connection: Connection, archive: Path) -> dict:
        executable = shutil.which(self._pg_restore_path)
        if executable is None:
            raise RestoreError("برای خواندن این آرشیو، pg_restore را نصب یا تنظیم کنید.")
        with subprocess.Popen(
            [executable, "--data-only", "--no-owner", "--no-privileges", "--file=-", str(archive)],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        ) as process:
            timer = threading.Timer(self._pg_tool_timeout, process.kill)
            timer.start()
            try:
                header = self._stage_sql(connection, process.stdout)
                if process.wait() != 0:
                    raise RestoreError("آرشیو با نسخهٔ pg_restore سازگار نیست یا ناقص است.")
                return header
            finally:
                timer.cancel()
                if process.poll() is None:
                    process.kill()

    def _stage_sql(self, connection: Connection, source) -> dict:
        # Spool rows as JSON so the dump order may differ from FK order. No SQL
        # from the input reaches the execution API.
        connection.exec_driver_sql("CREATE TEMP TABLE dump_rows (name TEXT, payload TEXT)")
        connection.exec_driver_sql("CREATE INDEX dump_rows_name ON dump_rows (name)")
        seen = set()
        batch = []
        legacy = {"user", "file", "channel", "bot_settings", "broadcast_job", "file_access_log"}
        current = set(Base.metadata.tables) - OPERATIONAL_TABLES
        ignored = IGNORED_TABLES | {"aerich"}
        old_tables = import_module("migrations.legacy.0001_sqlalchemy").TABLES

        def column_order(name, length):
            if name in ignored:
                return [str(index) for index in range(length)]
            columns = list(Base.metadata.tables[name].columns) if name in current and name not in old_tables else (
                old_tables.get(name, [])
            )
            if len(columns) != length:
                raise RestoreError("ترتیب ستون‌ها مشخص نیست. از COPY یا column-inserts استفاده کنید.")
            return [column.name for column in columns]

        def add(name, columns, values):
            if name in ignored:
                return
            if name not in legacy | current:
                raise RestoreError(f"جدول ناشناخته در dump: {name}")
            seen.add(name)
            if values is None:
                return
            if len(columns) != len(values) or len(set(columns)) != len(columns):
                raise RestoreError("ستون‌های dump نامعتبر است.")
            batch.append((name, json.dumps(dict(zip(columns, values, strict=True)))))
            if len(batch) >= _BATCH:
                connection.exec_driver_sql("INSERT INTO dump_rows VALUES (?, ?)", batch)
                batch.clear()

        def lines():
            remaining = self._max_bytes
            while raw := self._read_line(source, remaining):
                remaining -= len(raw)
                yield raw.decode("utf-8-sig")

        parse_dump(lines(), add, column_order)
        if batch:
            connection.exec_driver_sql("INSERT INTO dump_rows VALUES (?, ?)", batch)
        if seen == legacy:
            revision = "0001_sqlalchemy"
        elif seen == current:
            revision = "0001_initial"
        else:
            raise RestoreError("dump باید همهٔ جدول‌های یکی از نسخه‌های پشتیبانی‌شدهٔ Cutly را داشته باشد.")
        upgrade(connection, revision)
        metadata = MetaData()
        metadata.reflect(connection)
        for table in metadata.sorted_tables:
            result = connection.exec_driver_sql(
                "SELECT payload FROM dump_rows WHERE name = ? ORDER BY rowid", (table.name,),
            )
            for group in result.partitions(_BATCH):
                rows = (self._decode_sql_row(table, json.loads(payload)) for (payload,) in group)
                for _, same_columns in groupby(rows, key=lambda row: frozenset(row)):
                    connection.execute(table.insert(), list(same_columns))
        connection.exec_driver_sql("DROP TABLE dump_rows")
        return {"revision": revision}

    def _decode_sql_row(self, table: Table, row: dict) -> dict:
        decoded = self._decode_row(table, row)
        for name, value in decoded.items():
            if value is None:
                continue
            kind = table.columns[name].type.python_type
            if kind is int:
                decoded[name] = int(value)
            elif kind is bool:
                if str(value).lower() not in {"true", "false", "t", "f", "0", "1"}:
                    raise RestoreError("مقدار بولی dump نامعتبر است.")
                decoded[name] = str(value).lower() in {"true", "t", "1"}
            elif kind is bytes and isinstance(value, str) and value.startswith("\\x"):
                decoded[name] = bytes.fromhex(value[2:])
        return decoded

    def _read_line(self, source, remaining: int) -> bytes:
        line = source.readline(min(_MAX_LINE, remaining + 1))
        if len(line) > remaining or (line and not line.endswith(b"\n")):
            raise RestoreError("خط بک‌آپ ناقص است یا حجم آن بیش از حد مجاز است.")
        return line

    def _read_header(self, source) -> dict:
        line = self._read_line(source, self._max_bytes)
        try:
            header = json.loads(line)
        except json.JSONDecodeError as error:
            raise RestoreError("این فایل بک‌آپ دادهٔ ربات نیست.") from error
        if not isinstance(header, dict) or header.get("format") != DATA_FORMAT:
            raise RestoreError("این فایل بک‌آپ دادهٔ ربات نیست.")
        if header.get("version") == 2 and "revision" not in header:
            header["revision"] = "0001_sqlalchemy"
        elif header.get("version") != DATA_VERSION:
            raise RestoreError("نسخهٔ این بک‌آپ پشتیبانی نمی‌شود.")
        if header.get("revision") not in known_revisions():
            raise RestoreError("نسخهٔ این بک‌آپ پشتیبانی نمی‌شود.")
        return {**header, "_bytes": len(line)}

    def _load_rows(self, connection: Connection, source, header: dict) -> None:
        metadata = MetaData()
        metadata.reflect(connection)
        tables = [table for table in metadata.sorted_tables if table.name not in IGNORED_TABLES]
        names = [table.name for table in tables]
        declared = header.get("tables")
        if not isinstance(declared, list) or sorted(declared) != sorted(names):
            raise RestoreError("فهرست جدول‌های بک‌آپ ناقص یا ناسازگار است.")
        order = {name: index for index, name in enumerate(names)}
        counts = dict.fromkeys(names, 0)
        digest = hashlib.sha256()
        remaining = self._max_bytes - header["_bytes"]
        pending = []
        position = -1
        while line := self._read_line(source, remaining):
            remaining -= len(line)
            record = json.loads(line)
            if record.get("end") is True:
                if record.get("counts") != counts or record.get("sha256") != digest.hexdigest() or source.read(1):
                    raise RestoreError("checksum یا پایان بک‌آپ معتبر نیست.")
                if pending:
                    connection.execute(tables[position].insert(), pending)
                return
            name = record["table"]
            next_position = order.get(name, -1)
            if next_position < 0 or next_position < position:
                raise RestoreError("جدول ناشناخته است یا ترتیب جدول‌های بک‌آپ معتبر نیست.")
            if next_position != position:
                if pending:
                    connection.execute(tables[position].insert(), pending)
                    pending.clear()
                position = next_position
            table = tables[position]
            row = record["row"]
            if row.keys() != set(table.columns.keys()):
                raise RestoreError(f"ستون‌های {name} با اسکیمای بک‌آپ سازگار نیستند.")
            pending.append(self._decode_row(table, row))
            digest.update(line)
            counts[name] += 1
            if len(pending) >= _BATCH:
                connection.execute(table.insert(), pending)
                pending.clear()
        raise RestoreError("فایل بک‌آپ ناقص است (پایان فایل یافت نشد).")

    @staticmethod
    def _decode_row(table: Table, row: dict) -> dict:
        unknown = row.keys() - table.columns.keys()
        if unknown:
            raise RestoreError(f"ستون ناشناخته در {table.name}: {', '.join(sorted(unknown))}")
        decoded = {}
        for name, value in row.items():
            try:
                kind = table.columns[name].type.python_type
            except NotImplementedError:
                kind = object
            if value is not None and kind is bytes and isinstance(value, dict):
                value = base64.b64decode(value["$bytes"], validate=True)
            elif value is not None and kind is datetime and isinstance(value, str):
                value = as_utc(datetime.fromisoformat(value))
            decoded[name] = value
        return decoded

    # ---- step 2: replace live data (async, worker only) ----
    async def apply(
        self, staged: StagedRestore, *,
        before_replace: Callable[[AsyncConnection], Awaitable[None]] | None = None,
    ) -> dict[str, int]:
        path = Path(staged.staging_path).resolve()
        if path.parent != self._directory.resolve() or not path.name.startswith("staging-") or not path.is_file():
            raise RestoreError("فایل پیش‌نمایش دیگر موجود نیست.")
        staging = create_engine(f"sqlite:///{path}")
        tables = [table for table in Base.metadata.sorted_tables if table.name not in OPERATIONAL_TABLES]
        try:
            with staging.connect() as source:
                async with self._database.engine.begin() as target:
                    if target.dialect.name == "postgresql":
                        names = ", ".join(target.dialect.identifier_preparer.quote(table.name) for table in tables)
                        await target.exec_driver_sql(f"LOCK TABLE {names} IN SHARE ROW EXCLUSIVE MODE")
                    else:
                        await target.exec_driver_sql("BEGIN IMMEDIATE")
                    if before_replace is not None:
                        await before_replace(target)
                    for table in reversed(tables):
                        await target.execute(delete(table))
                    for table in tables:
                        result = source.execution_options(stream_results=True).execute(select(table))
                        for rows in result.mappings().partitions(_BATCH):
                            values = [dict(row) for row in rows]
                            if table.name == "broadcasts":
                                for row in values:
                                    if row["status"] in ("scheduled", "queued", "running"):
                                        row.update(status="cancelled", cancel_requested=True)
                            if target.dialect.name == "postgresql" and target.dialect.driver == "asyncpg":
                                raw = await target.get_raw_connection()
                                columns = list(table.columns.keys())
                                await raw.driver_connection.copy_records_to_table(
                                    table.name, schema_name="public", columns=columns,
                                    records=[tuple(row[column] for column in columns) for row in values],
                                )
                            else:
                                await target.execute(table.insert(), values)
                    if target.dialect.name == "postgresql":
                        await _reset_sequences(target, tables)
                    await target.execute(AppliedRestore.__table__.insert().values(id=path.stem))
        finally:
            staging.dispose()
        return dict(staged.counts)

    async def applied(self, staged: StagedRestore) -> bool:
        async with self._database.engine.connect() as connection:
            row = await connection.scalar(select(AppliedRestore.id).where(
                AppliedRestore.id == Path(staged.staging_path).stem,
            ))
            return row is not None


async def _reset_sequences(connection, tables: list[Table]) -> None:
    """Explicit ids were inserted; move each serial sequence past the maximum."""
    for table in tables:
        column = table.autoincrement_column
        if column is None:
            continue
        sequence = await connection.scalar(text(
            "SELECT quote_ident(n.nspname) || '.' || quote_ident(c.relname) "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.oid = pg_get_serial_sequence(:table, :column)::regclass"
        ), {"table": table.name, "column": column.name})
        if sequence is not None:
            maximum = await connection.scalar(select(func.max(column)))
            next_value = await connection.scalar(text("SELECT nextval(CAST(:sequence AS regclass))"),
                                                 {"sequence": sequence})
            await connection.exec_driver_sql(f"ALTER SEQUENCE {sequence} RESTART WITH {max((maximum or 0) + 1, next_value)}")
