"""PostgreSQL-only behaviour: partial unique index, RETURNING, sequences,
real concurrency and the migration's PostgreSQL storage options.

Skipped unless CUTLY_TEST_POSTGRES_URL points at a test server with CREATE
DATABASE privileges. Tests only modify the individual databases they create.
"""
from __future__ import annotations

import asyncio
import gzip
import os
import subprocess
import uuid
from pathlib import Path

import pytest
from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import create_async_engine

from container import Container
from core.enums import BroadcastAudience, BroadcastMode
from db.migrations import head_revision, upgrade
from db.operation_gate import OperationGate
from tests.conftest import make_settings, media

URL = os.environ.get("CUTLY_TEST_POSTGRES_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="CUTLY_TEST_POSTGRES_URL is not set")


@pytest.fixture
async def pg(tmp_path: Path, request):
    admin_url = make_url(URL)
    name = f"cutly_test_{uuid.uuid4().hex}"
    admin = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as connection:
            await connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
        container = Container(make_settings(tmp_path, db_url=admin_url.set(database=name).render_as_string(
            hide_password=False,
        )))
        try:
            await container.startup()
            async with container.database.engine.begin() as connection:
                await connection.run_sync(upgrade, getattr(request, "param", "head"))
            yield container
        finally:
            await container.shutdown()
            async with admin.connect() as connection:
                await connection.exec_driver_sql(f'DROP DATABASE "{name}" WITH (FORCE)')
    finally:
        await admin.dispose()


async def test_storage_tuning_and_partial_indexes(pg):
    async with pg.database.engine.connect() as connection:
        options = dict((await connection.execute(text(
            "SELECT relname, reloptions FROM pg_class WHERE relname IN ('links', 'users')"
        ))).all())
        partial = dict((await connection.execute(text(
            "SELECT indexname, indexdef FROM pg_indexes WHERE indexname IN "
            "('ix_users_admins', 'uq_broadcasts_single_running')"
        ))).all())
    assert options == {"links": ["fillfactor=90"], "users": ["fillfactor=90"]}
    assert "WHERE is_admin" in partial["ix_users_admins"]
    assert "WHERE" in partial["uq_broadcasts_single_running"]


async def test_download_cap_with_real_concurrency(pg):
    await pg.users.ensure(10)
    link = await pg.links.create(10, [media()], expires_at=None, max_downloads=5)
    results = await asyncio.gather(*(pg.links.reserve_download(link) for _ in range(40)))
    assert sorted(r for r in results if r is not None) == [1, 2, 3, 4, 5]


async def test_delivery_reservations_are_exact_across_connections(pg):
    await pg.users.ensure(10)
    link = await pg.links.create(10, [media()], expires_at=None, max_downloads=5)
    results = await asyncio.gather(*(pg.deliveries.reserve(link, 10) for _ in range(40)))
    assert sorted(result[1] for result in results if result) == [1, 2, 3, 4, 5]
    assert (await pg.stats.dashboard()).downloads == 0


async def test_postgres_restore_gate_waits_and_releases_pooled_locks(pg):
    second = OperationGate(pg.database.engine.url)
    entered = asyncio.Event()

    async def restore():
        async with second.restoration():
            entered.set()

    try:
        async with pg.operations.operation():
            task = asyncio.create_task(restore())
            await asyncio.sleep(0.1)
            assert not entered.is_set()
        await asyncio.wait_for(task, 5)
        assert entered.is_set()
        async with asyncio.timeout(5), pg.operations.operation():
            pass
    finally:
        await second.close()


@pytest.mark.parametrize("pg", ["0001_sqlalchemy", "0002_redesign"], indirect=True)
async def test_postgres_upgrades_published_revisions(pg):
    async with pg.database.engine.begin() as connection:
        revision = await connection.scalar(text("SELECT version_num FROM alembic_version"))
        if revision == "0001_sqlalchemy":
            await connection.execute(text('INSERT INTO "user" (userid, created_at) VALUES (40, now())'))
        else:
            await connection.execute(text("INSERT INTO users (id) VALUES (40)"))
        await connection.run_sync(upgrade)
        assert await connection.scalar(text("SELECT version_num FROM alembic_version")) == head_revision()
    assert await pg.users.profile(40)


async def test_single_running_broadcast_is_enforced(pg):
    await pg.users.ensure(1)
    jobs = [await pg.broadcasts.create(admin_id=1, mode=BroadcastMode.COPY, audience=BroadcastAudience.ALL,
                                       channel_ref=None, source_chat_id=1, source_message_id=1) for _ in range(5)]
    claims = await asyncio.gather(*(pg.broadcasts.claim(job) for job in jobs))
    assert claims.count(True) == 1 and claims.count(None) == 4


async def test_stats_and_backup_round_trip(pg, tmp_path):
    await pg.users.ensure(10)
    link = await pg.links.create(10, [media(), media()], expires_at=None, max_downloads=None)
    await pg.links.record_view(link, 10)
    stats = await pg.stats.dashboard()
    assert (stats.total_users, stats.total_links, stats.views_today) == (1, 1, 1)

    backup = await pg.backups.export_data()
    staged = pg.restores.stage(backup)
    await pg.restores.apply(staged)
    restored = await pg.links.create(10, [media()], expires_at=None, max_downloads=None)
    assert restored.id > link.id  # sequences were moved past the restored ids


def _client(version: int, name: str) -> list[str]:
    runtime_16 = os.environ.get("CUTLY_TEST_PG16_WSL_RUNTIME")
    runtime = os.environ.get(f"CUTLY_TEST_PG{version}_WSL_RUNTIME")
    if not runtime or not runtime_16:
        pytest.skip("set PostgreSQL WSL runtime locations for native dump tests")
    lib = f"{runtime}/usr/lib/x86_64-linux-gnu:{runtime_16}/usr/lib/x86_64-linux-gnu"
    return ["wsl", "-d", "Ubuntu-24.04", "--", "env", f"LD_LIBRARY_PATH={lib}",
            f"{runtime}/usr/lib/postgresql/{version}/bin/{name}"]


@pytest.mark.parametrize("variant", ["full", "data", "inserts", "column-inserts", "custom", "tar-gzip"])
async def test_dump_from_another_postgres_major(pg, tmp_path, monkeypatch, variant):
    other_url = os.environ.get("CUTLY_TEST_POSTGRES_OTHER_URL")
    if not other_url:
        pytest.skip("set a second PostgreSQL test server")
    await pg.users.ensure(10)
    original = await pg.links.create(10, [media(), media()], expires_at=None, max_downloads=7)
    await pg.links.set_caption(original, "کپشن با «نقل‌قول» و 'apostrophe'\nخط جدید")
    source = make_url(pg.settings.db_url).set(drivername="postgresql")
    async with pg.database.engine.connect() as connection:
        major = int(await connection.scalar(text("SHOW server_version_num"))) // 10000
    dump = _client(major, "pg_dump")
    restore = _client(18, "pg_restore")
    flags = {
        "full": [],
        "data": ["--data-only"],
        "inserts": ["--data-only", "--inserts"],
        "column-inserts": ["--data-only", "--column-inserts"],
        "custom": ["--format=custom"],
        "tar-gzip": ["--format=tar", "--data-only"],
    }[variant]
    raw = subprocess.run([*dump, *flags, source.render_as_string(hide_password=False)],
                         capture_output=True, check=True, timeout=30).stdout
    path = tmp_path / "uploaded-backup"
    path.write_bytes(gzip.compress(raw) if variant.endswith("-gzip") else raw)
    if variant in {"custom", "tar-gzip"}:
        from services import restore as module

        popen = subprocess.Popen

        def via_wsl(args, **options):
            if args[0] == "pg_restore":
                args = [*restore, *args[1:-1], Path(args[-1]).as_posix().replace("C:/", "/mnt/c/", 1)]
            return popen(args, **options)

        monkeypatch.setattr(module.shutil, "which", lambda executable: executable)
        monkeypatch.setattr(module.subprocess, "Popen", via_wsl)
    staged = pg.restores.stage(path)

    destination = make_url(other_url)
    db_name = f"cutly_test_{uuid.uuid4().hex}"
    admin = create_async_engine(destination, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as connection:
            await connection.exec_driver_sql(f'CREATE DATABASE "{db_name}"')
        target = Container(make_settings(tmp_path, db_url=destination.set(database=db_name).render_as_string(
            hide_password=False,
        )))
        try:
            await target.startup()
            async with target.database.engine.begin() as connection:
                await connection.run_sync(upgrade)
            await target.restores.apply(staged)
            link = await target.links.current(original.code)
            assert link and link.owner_id == 10 and link.media == original.media and link.max_downloads == 7
            assert link.caption == "کپشن با «نقل‌قول» و 'apostrophe'\nخط جدید"
        finally:
            await target.shutdown()
            async with admin.connect() as connection:
                await connection.exec_driver_sql(f'DROP DATABASE "{db_name}" WITH (FORCE)')
    finally:
        await admin.dispose()
